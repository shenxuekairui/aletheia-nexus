"""Chinese-labeled parameter editor and sectioned form builder."""

from __future__ import annotations

from copy import deepcopy

from aletheia_nexus.workbench.labels import (
    CHOICES,
    PARAMETER_HELP,
    PARAMETER_LABELS,
    field_label,
)


def parameter_editor(values: dict, *, labels: dict | None = None, prefix: str = ""):
    """Edit supported values, preserving JSON types and nested dicts."""
    from nicegui import ui

    labels = labels or {}
    controls = {}
    with ui.grid(columns=3).classes("w-full gap-3"):
        for key, value in values.items():
            full_key = f"{prefix}.{key}" if prefix else key
            title = labels.get(
                full_key,
                labels.get(
                    key,
                    PARAMETER_LABELS.get(
                        full_key, PARAMETER_LABELS.get(key, field_label(key))
                    ),
                ),
            )
            help_text = PARAMETER_HELP.get(full_key, PARAMETER_HELP.get(key, ""))
            if isinstance(value, dict):
                with ui.expansion(title, icon="tune").classes("col-span-3"):
                    if help_text:
                        ui.label(help_text).classes("an-muted text-xs")
                    controls[key] = (
                        "nested",
                        parameter_editor(value, labels=labels, prefix=full_key),
                    )
                continue
            with ui.column().classes("gap-1 w-full"):
                choices = CHOICES.get(full_key, CHOICES.get(key))
                if key == "use_system_proxy":
                    controls[key] = (
                        "optional_boolean",
                        ui.select(
                            {
                                "default": "遵循系统默认",
                                "yes": "使用系统代理",
                                "no": "不使用系统代理",
                            },
                            value="default"
                            if value is None
                            else "yes"
                            if value
                            else "no",
                            label=title,
                        )
                        .props("outlined dense")
                        .classes("w-full"),
                    )
                elif choices is not None and isinstance(value, str):
                    options = dict(choices)
                    if value not in options:
                        options[value] = value
                    controls[key] = (
                        "value",
                        ui.select(options, value=value, label=title)
                        .props("outlined dense")
                        .classes("w-full"),
                    )
                elif isinstance(value, bool):
                    controls[key] = ("value", ui.switch(title, value=value))
                elif isinstance(value, (int, float)):
                    if key in {"si_max_bytes", "max_bytes"}:
                        controls[key] = (
                            "mebibytes",
                            ui.number(
                                title.replace("字节", "MiB"),
                                value=value / 1048576,
                                min=0,
                                step=1,
                            )
                            .props("outlined dense")
                            .classes("w-full"),
                        )
                    else:
                        controls[key] = (
                            "integer" if isinstance(value, int) else "number",
                            ui.number(title, value=value)
                            .props("outlined dense")
                            .classes("w-full"),
                        )
                elif isinstance(value, (list, tuple)):
                    controls[key] = (
                        "lines",
                        ui.textarea(title, value="\n".join(str(v) for v in value))
                        .props("outlined dense autogrow")
                        .classes("w-full"),
                    )
                else:
                    controls[key] = (
                        "nullable" if value is None else "value",
                        ui.input(title, value=value or "")
                        .props("outlined dense")
                        .classes("w-full"),
                    )
                if help_text:
                    ui.label(help_text).classes("an-muted text-xs leading-5")

    def read() -> dict:
        output = {}
        for key, (kind, element) in controls.items():
            if kind == "nested":
                output[key] = element()
            elif kind == "lines":
                output[key] = [
                    line.strip()
                    for line in (element.value or "").splitlines()
                    if line.strip()
                ]
            elif kind == "optional_boolean":
                output[key] = {"default": None, "yes": True, "no": False}[element.value]
            elif kind == "mebibytes":
                if element.value is None:
                    raise ValueError(f"{key} 不能为空")
                output[key] = int(round(float(element.value) * 1048576))
            elif kind == "integer":
                output[key] = int(element.value)
            elif kind == "nullable":
                output[key] = (element.value or "").strip() or None
            else:
                output[key] = element.value
        return output

    def apply(incoming: dict) -> None:
        for key, (kind, element) in controls.items():
            if key not in incoming:
                continue
            val = incoming[key]
            if kind == "nested":
                element.apply(val)
            elif kind == "lines":
                element.set_value("\n".join(str(v) for v in val))
            elif kind == "optional_boolean":
                element.set_value("default" if val is None else "yes" if val else "no")
            elif kind == "mebibytes":
                element.set_value(val / 1048576)
            elif kind == "nullable":
                element.set_value(val or "")
            else:
                element.set_value(val)

    read.apply = apply
    return read


def parameter_sections(
    values: dict,
    *,
    common: tuple[str, ...] = (),
    advanced: tuple[str, ...] = (),
    expert: tuple[str, ...] = (),
    labels: dict | None = None,
):
    """Partition parameters into common / advanced / expert disclosures."""
    from nicegui import ui

    used = set(common) | set(advanced) | set(expert)
    remaining = tuple(k for k in values if k not in used)
    readers = []
    if common:
        readers.append(
            parameter_editor(
                {k: values[k] for k in common if k in values}, labels=labels
            )
        )
    if advanced:
        with ui.expansion("高级设置", icon="tune").classes("w-full"):
            readers.append(
                parameter_editor(
                    {k: values[k] for k in advanced if k in values}, labels=labels
                )
            )
    expert_keys = (*expert, *remaining)
    if expert_keys:
        with ui.expansion("专家设置", icon="engineering").classes("w-full"):
            readers.append(
                parameter_editor(
                    {k: values[k] for k in expert_keys if k in values}, labels=labels
                )
            )

    def read() -> dict:
        merged = deepcopy(values)
        for reader in readers:
            merged.update(reader())
        return merged

    def apply(incoming: dict) -> None:
        for reader in readers:
            reader.apply(incoming)

    read.apply = apply
    return read
