"""SourceAFIS as the clock uses it: the scanner's resolution and the gallery entry the matcher consumes."""

# Standard library imports
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
  # Standard library imports
  from uuid import UUID

  # Third party imports
  from timeclock_afis import Template
  from timeclock_schema.enums import Finger

SCAN_DPI: Final = 512.0
"""The reader's image resolution, given to every `Template.from_image` and so to what is stored."""


@dataclass(frozen=True, slots=True)
class AfisGalleryPrint:
  """One finger's active SourceAFIS version as the matcher consumes it; a scan scores the best of its templates."""

  print_id: UUID  # the fingerprint's id, as `GalleryPrint.print_id`
  employee_id: int
  finger: Finger
  templates: tuple[Template, ...]
