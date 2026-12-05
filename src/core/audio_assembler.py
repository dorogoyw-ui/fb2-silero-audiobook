"""
Модуль склейки аудиофайлов.
Объединяет аудиофрагменты в главы и главы в финальный MP3-файл.
Использует прямой вызов ffmpeg вместо pydub (pydub требует audioop,
который удалён из стандартной библиотеки Python 3.13+).
"""

from __future__ import annotations

import json
import logging
import math
import os
import shutil
import subprocess as sp
import tempfile
import threading
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from src.utils.exceptions import PipelineCanceledError
from src.core.pause_policy import (
    CHAPTER_TARGET_FINAL_SILENCE,
    measure_wav_edge_silence,
    read_edge_silence,
    required_padding,
    write_edge_silence,
)

logger = logging.getLogger(__name__)

_FFMPEG_ERROR_TAIL_CHARS = 4096


class AudioAssembler:
    """Склейка аудиофрагментов в главы и книгу через ffmpeg."""

    def __init__(self, sample_rate: int = 22050):
        self.sample_rate = sample_rate
        self._ffmpeg = self._find_ffmpeg()
        self._audio_probe_warnings: set[str] = set()

    @staticmethod
    def _find_ffmpeg() -> str:
        exe = shutil.which("ffmpeg")
        if exe is None:
            raise RuntimeError(
                "ffmpeg не найден. Установите ffmpeg:\n"
                "  winget install ffmpeg            # Windows"
            )
        return exe

    @staticmethod
    def _check_canceled(cancel_event: Optional[threading.Event]) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise PipelineCanceledError("Обработка отменена пользователем")

    def _run_ffmpeg(
        self,
        args: List[str],
        cancel_event: Optional[threading.Event] = None,
        **kwargs,
    ) -> None:
        self._check_canceled(cancel_event)
        cmd = [self._ffmpeg] + args
        logger.debug("ffmpeg: %s", " ".join(str(a) for a in cmd))
        process = sp.Popen(cmd, stdout=sp.PIPE, stderr=sp.PIPE, **kwargs)
        try:
            while True:
                try:
                    _, stderr_bytes = process.communicate(timeout=0.1)
                    break
                except sp.TimeoutExpired:
                    if cancel_event is None or not cancel_event.is_set():
                        continue
                    process.terminate()
                    try:
                        _, stderr_bytes = process.communicate(timeout=2.0)
                    except sp.TimeoutExpired:
                        process.kill()
                        _, stderr_bytes = process.communicate()
                    raise PipelineCanceledError("Обработка отменена пользователем")
        except BaseException:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=2.0)
                except sp.TimeoutExpired:
                    process.kill()
                    process.wait()
            raise

        if process.returncode:
            stderr = stderr_bytes.decode("utf-8", errors="replace") if stderr_bytes else ""
            logger.error("ffmpeg error (code %d): %s", process.returncode, stderr)
            stderr_tail = stderr[-_FFMPEG_ERROR_TAIL_CHARS:]
            if len(stderr) > len(stderr_tail):
                stderr_tail = "[начало stderr опущено; показан диагностический хвост]\n" + stderr_tail
            raise RuntimeError(f"Ошибка ffmpeg (код {process.returncode}): {stderr_tail}")

    def _make_silence(
        self,
        path: Path,
        duration_sec: float,
        cancel_event: Optional[threading.Event] = None,
    ) -> Path:
        self._run_ffmpeg([
            "-f", "lavfi",
            "-i", f"anullsrc=r={self.sample_rate}:cl=mono",
            "-t", str(duration_sec),
            "-acodec", "pcm_s16le",
            str(path),
        ], cancel_event=cancel_event)
        return path

    def assemble_chapter(
        self,
        segments: List[Tuple[Path, float]],
        output_path: Path,
        cancel_event: Optional[threading.Event] = None,
    ) -> Path:
        logger.info("Склейка главы: %d фрагментов", len(segments))
        output_path.parent.mkdir(parents=True, exist_ok=True)

        # На Windows CreateProcess ограничивает длину командной строки.
        # Небольшие чанки уменьшают число -i и длину аргументов ffmpeg.
        chunk_size = 8

        with tempfile.TemporaryDirectory(prefix="chapter_") as tmp_dir:
            tmp_root = Path(tmp_dir)
            chunk_files = []
            
            for i in range(0, len(segments), chunk_size):
                chunk_segments = segments[i:i + chunk_size]
                chunk_output = tmp_root / f"chunk_{i:04d}.wav"
                
                input_args: List[str] = []
                filters: List[str] = []
                concat_inputs: List[str] = []
                input_index = 0

                previous_edge = None
                for idx, (audio_path, target) in enumerate(chunk_segments):
                    self._check_canceled(cancel_event)
                    current_edge = read_edge_silence(audio_path)
                    pause = required_padding(target, previous_edge, current_edge)
                    pause_samples = max(0, round(pause * self.sample_rate))
                    if pause_samples > 0:
                        pause_label = f"pause_{idx}"
                        filters.append(
                            f"anullsrc=r={self.sample_rate}:cl=mono,"
                            f"atrim=end_sample={pause_samples},asetpts=PTS-STARTPTS"
                            f"[{pause_label}]"
                        )
                        concat_inputs.append(f"[{pause_label}]")

                    if not audio_path.exists():
                        logger.warning("Файл не найден: %s", audio_path)
                        continue

                    input_args.extend(["-i", str(audio_path)])
                    audio_label = f"segment_{idx}"
                    filters.append(
                        f"[{input_index}:a:0]"
                        f"aformat=sample_fmts=s16:sample_rates={self.sample_rate}:"
                        f"channel_layouts=mono,asetpts=PTS-STARTPTS[{audio_label}]"
                    )
                    concat_inputs.append(f"[{audio_label}]")
                    input_index += 1
                    previous_edge = current_edge

                if not concat_inputs:
                    continue

                filters.append(
                    "".join(concat_inputs)
                    + f"concat=n={len(concat_inputs)}:v=0:a=1[chapter]"
                )
                filter_graph = ";\n".join(filters)

                # Не передаём большой filter graph через командную строку:
                # на Windows это может приводить к WinError 206.
                filter_script = tmp_root / f"filter_{i:04d}.txt"
                filter_script.write_text(filter_graph, encoding="utf-8")

                self._check_canceled(cancel_event)
                self._run_ffmpeg([
                    *input_args,
                    "-filter_complex_script", str(filter_script),
                    "-map", "[chapter]",
                    "-acodec", "pcm_s16le",
                    "-ac", "1",
                    "-ar", str(self.sample_rate),
                    "-y", str(chunk_output),
                ], cancel_event=cancel_event)
                chunk_files.append(chunk_output)

            if not chunk_files:
                raise FileNotFoundError("Нет ни одного валидного аудиофайла для склейки главы")

            if len(chunk_files) == 1:
                shutil.copy2(chunk_files[0], output_path)
            else:
                list_file = tmp_root / "chunk_list.txt"
                with open(list_file, "w", encoding="utf-8") as f:
                    for p in chunk_files:
                        f.write(f"file '{p.resolve()}'\n")

                self._check_canceled(cancel_event)
                self._run_ffmpeg([
                    "-f", "concat",
                    "-safe", "0",
                    "-i", str(list_file),
                    "-acodec", "pcm_s16le",
                    "-ac", "1",
                    "-ar", str(self.sample_rate),
                    "-y", str(output_path),
                ], cancel_event=cancel_event)

        self._check_canceled(cancel_event)
        duration = self.get_audio_duration(output_path)
        chapter_edge = measure_wav_edge_silence(output_path)
        if chapter_edge is not None:
            write_edge_silence(output_path, chapter_edge)
        logger.info("Глава сохранена: %s (%.1f сек)", output_path, duration)
        return output_path

    def assemble_book(
        self,
        chapter_paths: List[Path],
        output_path: Path,
        chapter_pause: float = CHAPTER_TARGET_FINAL_SILENCE,
        progress_callback: Optional[Callable[[int, int], None]] = None,
        cancel_event: Optional[threading.Event] = None,
        output_format: str = "mp3",
        chapter_titles: Optional[List[str]] = None,
        m4b_bitrate: int = 57,
        mp3_bitrate: int = 192,
    ) -> Path:
        logger.info("Склейка книги: %d глав -> %s (%s)", len(chapter_paths), output_path, output_format)
        output_path.parent.mkdir(parents=True, exist_ok=True)

        with tempfile.TemporaryDirectory(prefix="book_") as tmp_dir:
            tmp_root = Path(tmp_dir)
            file_list_paths: List[Path] = []
            total = len(chapter_paths)
            previous_edge = None
            chapter_durations: List[float] = []

            for i, chapter_path in enumerate(chapter_paths):
                self._check_canceled(cancel_event)
                current_edge = read_edge_silence(chapter_path)
                pause = required_padding(
                    chapter_pause, previous_edge, current_edge, fallback_padding=1.5,
                )
                if i > 0 and pause > 0:
                    silence_path = tmp_root / f"pause_{i}.wav"
                    self._make_silence(silence_path, pause, cancel_event)
                    file_list_paths.append(silence_path)

                if not chapter_path.exists():
                    logger.warning("Глава не найдена: %s", chapter_path)
                    continue

                file_list_paths.append(chapter_path)
                chapter_durations.append(self.get_audio_duration(chapter_path))
                previous_edge = current_edge

                if progress_callback:
                    progress_callback(i + 1, total)

            if not file_list_paths:
                raise FileNotFoundError("Нет ни одной валидной главы для склейки книги")

            list_file = tmp_root / "filelist.txt"
            with open(list_file, "w", encoding="utf-8") as f:
                for p in file_list_paths:
                    f.write(f"file '{p.resolve()}'\n")

            merged_wav = tmp_root / "merged.wav"
            self._check_canceled(cancel_event)
            self._run_ffmpeg([
                "-f", "concat",
                "-safe", "0",
                "-i", str(list_file),
                "-acodec", "pcm_s16le",
                "-ac", "1",
                "-ar", str(self.sample_rate),
                "-y", str(merged_wav),
            ], cancel_event=cancel_event)

            self._check_canceled(cancel_event)
            if output_format == "m4b":
                self._run_ffmpeg_m4b(
                    merged_wav, output_path, chapter_durations, chapter_titles, m4b_bitrate, cancel_event
                )
            else:
                self._run_ffmpeg([
                    "-i", str(merged_wav),
                    "-codec:a", "libmp3lame",
                    "-b:a", f"{mp3_bitrate}k",
                    "-q:a", "0",
                    "-y", str(output_path),
                ], cancel_event=cancel_event)

        self._check_canceled(cancel_event)
        duration_min = self.get_audio_duration(output_path) / 60
        logger.info("Аудиокнига сохранена: %s (%.1f мин)", output_path, duration_min)
        return output_path

    def _run_ffmpeg_m4b(
        self,
        input_path: Path,
        output_path: Path,
        chapter_durations: List[float],
        chapter_titles: Optional[List[str]],
        m4b_bitrate: int = 57,
        cancel_event: Optional[threading.Event] = None,
    ) -> None:
        """Создание M4B файла с главами (AAC codec)."""
        self._check_canceled(cancel_event)

        # Создаем файл метаданных глав в формате FFmpeg metadata
        metadata_file = input_path.parent / "chapters.txt"
        current_time = 0.0

        with open(metadata_file, "w", encoding="utf-8") as f:
            f.write(";FFMETADATA\n")
            for i, duration in enumerate(chapter_durations):
                title = chapter_titles[i] if chapter_titles and i < len(chapter_titles) else f"Глава {i + 1}"
                start_time = current_time * 1000000  # в микросекундах
                f.write(f"[CHAPTER]\n")
                f.write(f"TIMEBASE=1/1000000\n")
                f.write(f"START={int(start_time)}\n")
                f.write(f"END={int(start_time + duration * 1000000)}\n")
                f.write(f"title={title}\n")
                current_time += duration

        self._check_canceled(cancel_event)
        self._run_ffmpeg([
            "-i", str(input_path),
            "-i", str(metadata_file),
            "-map_metadata", "1",
            "-map_chapters", "1",
            "-codec:a", "aac",
            "-ac", "1",
            "-b:a", f"{m4b_bitrate}k",
            "-ar", "22050",
            "-movflags", "+faststart",
            "-y", str(output_path),
        ], cancel_event=cancel_event)

    def cleanup_temp_files(self, temp_dir: Path):
        if temp_dir.exists():
            shutil.rmtree(temp_dir)
            logger.debug("Временные файлы удалены: %s", temp_dir)

    def get_audio_duration(self, audio_path: Path) -> float:
        info = self.get_audio_info(audio_path)
        return float(info.get("duration_seconds") or 0.0)

    def get_audio_info(self, audio_path: Path) -> dict:
        empty = {
            "duration_seconds": None,
            "bitrate_bps": None,
            "sample_rate": None,
        }
        if not audio_path.exists():
            return empty
        ffprobe = shutil.which("ffprobe")
        if ffprobe is None:
            self._warn_audio_probe_once("missing", "ffprobe не найден")
            return empty
        try:
            result = sp.run(
                [
                    ffprobe, "-v", "quiet", "-print_format", "json",
                    "-show_format", "-show_streams", str(audio_path),
                ],
                capture_output=True,
                check=True,
                timeout=10.0,
            )
            data = json.loads(result.stdout)
            audio_stream = next(
                (stream for stream in data.get("streams", []) if stream.get("codec_type") == "audio"),
                {},
            )
            format_data = data.get("format", {})
            return {
                "duration_seconds": _first_positive_number(
                    format_data.get("duration"), audio_stream.get("duration"),
                ),
                "bitrate_bps": _first_positive_number(
                    format_data.get("bit_rate"), audio_stream.get("bit_rate"),
                ),
                "sample_rate": _optional_number(audio_stream.get("sample_rate")),
            }
        except sp.TimeoutExpired:
            self._warn_audio_probe_once("timeout", "ffprobe превысил лимит времени")
            return empty
        except OSError:
            self._warn_audio_probe_once("missing", "ffprobe не найден")
            return empty
        except (sp.CalledProcessError, json.JSONDecodeError, AttributeError, TypeError, ValueError) as exc:
            self._warn_audio_probe_once(type(exc).__name__, "ffprobe вернул некорректные данные")
            return empty

    def _warn_audio_probe_once(self, key: str, message: str) -> None:
        warnings = getattr(self, "_audio_probe_warnings", None)
        if warnings is None:
            warnings = self._audio_probe_warnings = set()
        if key not in warnings:
            warnings.add(key)
            logger.warning("%s", message)


def _optional_number(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
        if not math.isfinite(number) or number <= 0:
            return None
        return int(number) if number.is_integer() else number
    except (TypeError, ValueError):
        return None


def _first_positive_number(*values):
    for value in values:
        number = _optional_number(value)
        if number is not None:
            return number
    return None