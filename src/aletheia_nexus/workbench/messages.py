"""Compatibility exports for :mod:`aletheia_nexus.services.messages`."""

import sys

from aletheia_nexus.services import messages as _impl
from aletheia_nexus.services.messages import error_record as error_record
from aletheia_nexus.services.messages import user_message as user_message

sys.modules[__name__] = _impl
