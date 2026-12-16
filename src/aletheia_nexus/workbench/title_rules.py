"""Compatibility exports for :mod:`aletheia_nexus.services.title_rules`."""

import sys

from aletheia_nexus.services import title_rules as _impl
from aletheia_nexus.services.title_rules import (
    TitleTranslationState as TitleTranslationState,
)
from aletheia_nexus.services.title_rules import (
    classify_title_translation_state as classify_title_translation_state,
)
from aletheia_nexus.services.title_rules import contains_cjk as contains_cjk
from aletheia_nexus.services.title_rules import (
    contains_latin_word as contains_latin_word,
)
from aletheia_nexus.services.title_rules import (
    is_likely_formula_or_code_title as is_likely_formula_or_code_title,
)
from aletheia_nexus.services.title_rules import (
    needs_chinese_title as needs_chinese_title,
)
from aletheia_nexus.services.title_rules import (
    validate_target_title as validate_target_title,
)

sys.modules[__name__] = _impl
