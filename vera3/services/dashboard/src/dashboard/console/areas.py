"""The rule lives in `vera_shared.office.areas`: the bot reads it too."""
from vera_shared.office.areas import (
    PERSONAL,
    WORK,
    WORK_HOSTS_ENV,
    WORK_PROJECTS_ENV,
    Area,
    AreaRules,
    area_of,
    load_rules,
)

__all__ = ["PERSONAL", "WORK", "WORK_HOSTS_ENV", "WORK_PROJECTS_ENV", "Area", "AreaRules", "area_of", "load_rules"]
