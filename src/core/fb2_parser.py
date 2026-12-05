
"""
Модуль парсинга FB2-файлов.
Извлекает структуру глав, метаданные и очищает текст от нетекстовых элементов.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import List

import defusedxml.ElementTree as ET

logger = logging.getLogger(__name__)


@dataclass
class BookMetadata:
    """Метаданные книги."""
    title: str = ""
    author: str = ""
    lang: str = "ru"


@dataclass
class Chapter:
    """Глава книги."""
    title: str = ""
    paragraphs: List[str] = field(default_factory=list)


@dataclass
class ParsedBook:
    """Результат парсинга книги."""
    metadata: BookMetadata = field(default_factory=BookMetadata)
    chapters: List[Chapter] = field(default_factory=list)


class FB2Parser:
    """Парсер FB2-файлов."""

    NS = {
        "fb": "http://www.gribuser.ru/xml/fictionbook/2.0",
        "xlink": "http://www.w3.org/1999/xlink",
    }

    REMOVE_TAGS = {
        "image",
        "empty-line",
        "poem",
        "subtitle",
        "epigraph",
        "cite",
        "stanza",
        "v",
    }

    def parse(self, path: Path | str) -> ParsedBook:
        """Парсинг FB2-файла."""
        path = Path(path)

        if not path.exists():
            raise FileNotFoundError(f"Файл не найден: {path}")

        logger.info("Парсинг FB2: %s", path)

        try:
            tree = ET.parse(str(path))
            root = tree.getroot()
        except ET.ParseError as e:
            raise ValueError(f"Ошибка парсинга XML: {e}")

        has_ns = "{" in root.tag
        ns = self.NS if has_ns else {}

        metadata = self._parse_metadata(root, ns)
        chapters = self._parse_chapters(root, ns)

        logger.info(
            "Завершён парсинг: '%s' (%s), глав: %d",
            metadata.title,
            metadata.lang,
            len(chapters),
        )

        # Диагностика первых абзацев распознанных глав.
        for chapter_index, chapter in enumerate(chapters[:5]):
            logger.info(
                "FB2 PARSER: глава %d, название=%r, абзацев=%d",
                chapter_index,
                chapter.title,
                len(chapter.paragraphs),
            )

            for paragraph_index, paragraph in enumerate(
                chapter.paragraphs[:5]
            ):
                logger.info(
                    "FB2 PARSER: глава %d, абзац %d: %s",
                    chapter_index,
                    paragraph_index,
                    paragraph[:300],
                )

        return ParsedBook(metadata=metadata, chapters=chapters)

    @staticmethod
    def _tag(element: ET.Element) -> str:
        """Получить имя XML-тега без пространства имён."""
        return element.tag.split("}")[-1] if "}" in element.tag else element.tag

    def _parse_metadata(
        self,
        root: ET.Element,
        ns: dict,
    ) -> BookMetadata:
        """Извлечение метаданных из FB2."""
        metadata = BookMetadata()

        title_info = (
            root.find(".//fb:title-info", ns)
            if ns
            else root.find(".//title-info")
        )

        if title_info is None:
            logger.warning("Не найден блок title-info")
            return metadata

        title_elem = (
            title_info.find("fb:book-title", ns)
            if ns
            else title_info.find("book-title")
        )

        if title_elem is not None and title_elem.text:
            metadata.title = title_elem.text.strip()

        author = (
            title_info.find("fb:author", ns)
            if ns
            else title_info.find("author")
        )

        if author is not None:
            first_name = self._get_text(
                author,
                "fb:first-name" if ns else "first-name",
                ns,
            )
            last_name = self._get_text(
                author,
                "fb:last-name" if ns else "last-name",
                ns,
            )
            metadata.author = f"{first_name} {last_name}".strip()

        lang_elem = (
            title_info.find("fb:lang", ns)
            if ns
            else title_info.find("lang")
        )

        if lang_elem is not None and lang_elem.text:
            metadata.lang = lang_elem.text.strip().lower()[:2]

        return metadata

    def _parse_chapters(
        self,
        root: ET.Element,
        ns: dict,
    ) -> List[Chapter]:
        """Извлечение глав из FB2 с сохранением текста вне секций."""
        chapters: List[Chapter] = []

        body = (
            root.find("fb:body", ns)
            if ns
            else root.find("body")
        )

        if body is None:
            logger.warning("Не найден блок body")
            return chapters

        sections = [
            child
            for child in body
            if self._tag(child) == "section"
        ]

        # ВАЖНО:
        # В FB2 текст может находиться непосредственно внутри body,
        # до первой section. Раньше этот текст полностью терялся,
        # если в body присутствовала хотя бы одна section.
        body_paragraphs = self._collect_direct_paragraphs(
            body,
            ns,
            skip_sections=True,
        )

        if body_paragraphs:
            intro = Chapter(
                title="",
                paragraphs=body_paragraphs,
            )
            chapters.append(intro)

            logger.info(
                "FB2: найдено %d абзацев непосредственно в body",
                len(body_paragraphs),
            )

        if not sections:
            if not chapters:
                paragraphs = self._collect_direct_paragraphs(
                    body,
                    ns,
                    skip_sections=False,
                )

                if paragraphs:
                    chapters.append(
                        Chapter(paragraphs=paragraphs)
                    )

            return chapters

        for section_index, section in enumerate(sections):
            chapter = self._parse_section(section, ns)

            if chapter.paragraphs:
                chapters.append(chapter)

            # Обрабатываем вложенные секции как отдельные главы.
            self._append_nested_sections(
                section,
                chapters,
                ns,
            )

        return chapters

    def _append_nested_sections(
        self,
        parent: ET.Element,
        chapters: List[Chapter],
        ns: dict,
    ) -> None:
        """Добавить вложенные секции, не дублируя их текст."""
        for child in parent:
            if self._tag(child) != "section":
                continue

            chapter = self._parse_section(child, ns)

            if chapter.paragraphs:
                chapters.append(chapter)

            self._append_nested_sections(
                child,
                chapters,
                ns,
            )

    def _parse_section(
        self,
        section: ET.Element,
        ns: dict,
    ) -> Chapter:
        """Парсинг одной секции в главу."""
        chapter = Chapter()

        title_elem = (
            section.find("fb:title", ns)
            if ns
            else section.find("title")
        )

        if title_elem is not None:
            chapter.title = self._get_inner_text(title_elem).strip()

        chapter.paragraphs = self._collect_direct_paragraphs(
            section,
            ns,
            skip_sections=True,
            skip_title=True,
        )

        # Убираем только повтор заголовка в начале главы.
        if chapter.title and chapter.paragraphs:
            normalized_title = self._normalize_heading(
                chapter.title
            )

            while (
                chapter.paragraphs
                and self._normalize_heading(
                    chapter.paragraphs[0]
                ) == normalized_title
            ):
                chapter.paragraphs.pop(0)

        return chapter

    def _collect_direct_paragraphs(
        self,
        element: ET.Element,
        ns: dict,
        *,
        skip_sections: bool,
        skip_title: bool = False,
    ) -> List[str]:
        """
        Собрать абзацы в исходном порядке.

        Не использует findparent(), поскольку ElementTree
        не предоставляет этот метод.
        """
        paragraphs: List[str] = []

        def walk(node: ET.Element) -> None:
            for child in node:
                tag = self._tag(child)

                if tag in self.REMOVE_TAGS:
                    continue

                if skip_sections and tag == "section":
                    continue

                if skip_title and tag == "title":
                    continue

                if tag == "p":
                    text = self._get_inner_text(child).strip()

                    if text:
                        paragraphs.append(text)

                    continue

                walk(child)

        walk(element)
        return paragraphs

    @staticmethod
    def _normalize_heading(text: str) -> str:
        """Нормализация заголовка для сравнения."""
        normalized = " ".join(text.split())
        normalized = re.sub(r"^[\s.·•]+", "", normalized)
        return normalized.casefold()

    def _get_text(
        self,
        element: ET.Element,
        tag: str,
        ns: dict,
    ) -> str:
        """Получение текста из дочернего элемента."""
        child = (
            element.find(tag, ns)
            if ns
            else element.find(tag)
        )

        if child is not None and child.text:
            return child.text.strip()

        return ""

    def _get_inner_text(
        self,
        element: ET.Element,
    ) -> str:
        """Получение всего текста внутри элемента."""
        parts: list[str] = []
        self._collect_text(element, parts)
        return "".join(parts)

    def _collect_text(
        self,
        element: ET.Element,
        parts: list,
    ) -> None:
        """Рекурсивный сбор текста с исключением ненужных элементов."""
        if element.text:
            parts.append(element.text)

        for child in element:
            tag = self._tag(child)

            if tag not in self.REMOVE_TAGS:
                self._collect_text(child, parts)

            if child.tail:
                parts.append(child.tail)
