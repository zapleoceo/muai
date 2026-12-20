"""Which connectors appear in the owner's hub screens."""

_ARCHIVED = {("stepan", "stepan"), ("itstep", "crm")}


def visible_in_personal_hub(project: str, slug: str) -> bool:
    return (project, slug) not in _ARCHIVED
