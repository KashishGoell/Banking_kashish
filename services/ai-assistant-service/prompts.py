"""Prompt templates are versioned YAML assets in /prompts (never hard-coded in functions).

File name: <template-id>.v<version>.yaml with keys id, version, description, parameters, system, few_shot, user_template.
Placeholders use {{name}} so JSON braces in prompts never need escaping.
"""
import glob
import os
from dataclasses import dataclass, field

import yaml


@dataclass
class PromptTemplate:
    id: str
    version: str
    description: str
    system: str
    user_template: str
    few_shot: list[dict] = field(default_factory=list)
    parameters: dict = field(default_factory=dict)

    @property
    def ref(self) -> str:
        return f"{self.id}@v{self.version}"

    def render_user(self, **values) -> str:
        text = self.user_template
        for key, value in values.items():
            text = text.replace("{{" + key + "}}", str(value))
        return text

    def messages(self, **values) -> list[dict]:
        msgs = [{"role": "system", "content": self.system.strip()}]
        for shot in self.few_shot:
            msgs.append({"role": "user", "content": shot["user"].strip()})
            msgs.append({"role": "assistant", "content": shot["assistant"].strip()})
        msgs.append({"role": "user", "content": self.render_user(**values).strip()})
        return msgs


class PromptRegistry:
    def __init__(self, directory: str):
        self.directory = directory
        self._templates: dict[tuple[str, str], PromptTemplate] = {}
        self.reload()

    def reload(self) -> None:
        self._templates.clear()
        for path in sorted(glob.glob(os.path.join(self.directory, "*.yaml"))):
            with open(path, encoding="utf-8") as fh:
                data = yaml.safe_load(fh)
            tpl = PromptTemplate(id=data["id"], version=str(data["version"]), description=data.get("description", ""),
                                 system=data["system"], user_template=data.get("user_template", "{{question}}"),
                                 few_shot=data.get("few_shot") or [], parameters=data.get("parameters") or {})
            self._templates[(tpl.id, tpl.version)] = tpl

    def get(self, template_id: str, version: str) -> PromptTemplate:
        try:
            return self._templates[(template_id, str(version))]
        except KeyError:
            raise KeyError(f"Prompt template {template_id} v{version} not found in {self.directory}")

    def catalog(self) -> list[dict]:
        return [{"id": t.id, "version": t.version, "description": t.description, "few_shot_examples": len(t.few_shot),
                 "parameters": t.parameters} for t in self._templates.values()]
