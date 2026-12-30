"""Splits a Markdown document into section-anchored chunks that are exact source slices."""

from rbac_parsing.anchors import section_anchor
from rbac_parsing.chunker import PARSER_VERSION, chunk_document

__all__ = ["PARSER_VERSION", "chunk_document", "section_anchor"]
