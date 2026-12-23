"""CloudFormation 템플릿을 시험에서 읽고 푸는 도구 (대역): 짧은 태그를 긴 꼴로 읽고, 조건을 값으로 바꾸고,
조건을 푼 뒤의 모양(고른 쪽의 Fn::If, 조건이 참인 리소스 · 출력)을 만든다. AWS 를 부르지 않는다."""
import re
from pathlib import Path

import yaml


class _TemplateLoader(yaml.SafeLoader):
    """!Ref, !Sub 같은 짧은 표기를 긴 표기({"Ref": …}, {"Fn::Sub": …})로 읽는다."""


def _short_form(loader, suffix, node):
    if isinstance(node, yaml.ScalarNode):
        value = loader.construct_scalar(node)
    elif isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node, deep=True)
    else:
        value = loader.construct_mapping(node, deep=True)
    if suffix == "GetAtt" and isinstance(value, str):
        value = value.split(".", 1)
    return {suffix if suffix in ("Ref", "Condition") else "Fn::" + suffix: value}


_TemplateLoader.add_multi_constructor("!", _short_form)
_TEMPLATES = {}


def load_safe_yaml(stream, loader_cls):
    """yaml.load(stream, loader_cls) 와 같은 동작. loader_cls 는 yaml.SafeLoader 의 하위 클래스만 받는다
    (CloudFormation 짧은 태그용 생성자를 더한 SafeLoader 라 임의 객체를 만들지 않는다)."""
    if not (isinstance(loader_cls, type) and issubclass(loader_cls, yaml.SafeLoader)):
        raise TypeError("loader_cls must be a yaml.SafeLoader subclass")
    loader = loader_cls(stream)
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


def template_of(path: Path) -> dict:
    if path not in _TEMPLATES:
        _TEMPLATES[path] = load_safe_yaml(path.read_text(encoding="utf-8"), _TemplateLoader)
    return _TEMPLATES[path]


def evaluate(node, values: dict, conditions: dict | None = None):
    """템플릿 식 하나를 값으로. values: 파라미터와 리소스 속성. 모르는 식은 KeyError/AssertionError 로 드러난다."""
    if isinstance(node, list):
        return [evaluate(item, values, conditions) for item in node]
    if not isinstance(node, dict) or len(node) != 1:
        return node
    (name, arg), = node.items()
    if name == "Ref":
        return values[arg]
    if name == "Fn::GetAtt":
        return values[".".join(arg)]
    if name == "Fn::Sub":
        text, extra = (arg, {}) if isinstance(arg, str) else (arg[0], arg[1])
        scope = {**values, **{key: evaluate(item, values, conditions) for key, item in extra.items()}}
        return re.sub(r"\$\{([^}]+)\}", lambda found: str(scope[found.group(1)]), text)
    if name == "Fn::Equals":
        left, right = (evaluate(item, values, conditions) for item in arg)
        return left == right
    if name == "Fn::Join":
        delimiter, items = arg
        items = evaluate(items, values, conditions)
        items = ([part for part in items.split(",") if part] if isinstance(items, str) else items)   # CommaDelimitedList 파라미터
        return str(delimiter).join(str(item) for item in items)
    if name == "Fn::Not":
        return not evaluate(arg[0], values, conditions)
    if name == "Fn::And":
        return all(evaluate(item, values, conditions) for item in arg)
    if name == "Fn::Or":
        return any(evaluate(item, values, conditions) for item in arg)
    if name == "Condition":
        return conditions[arg]
    if name == "Fn::If":
        return evaluate(arg[1] if conditions[arg[0]] else arg[2], values, conditions)
    if name.startswith("Fn::"):
        raise AssertionError(f"이 시험의 CloudFormation 대역이 모르는 식: {name}")
    return node


_GONE = object()        # prune() 이 지운 자리 (조건이 거짓인 리소스·출력, AWS::NoValue)


def conditions_of(template: dict, values: dict) -> dict:
    """템플릿의 Conditions 를 값으로. 뒤의 조건은 앞의 조건을 참조할 수 있다 ({"Condition": 이름})."""
    conditions: dict = {}
    for key, node in (template.get("Conditions") or {}).items():
        conditions[key] = evaluate(node, values, conditions)
    return conditions


def prune(node, conditions: dict):
    """CloudFormation 이 조건을 푼 뒤의 모양: Fn::If 는 고른 쪽만, AWS::NoValue 와 조건이 거짓인 리소스·출력은 없다.

    고르지 않은 쪽의 Fn::ImportValue · Ref 는 읽히지 않는다 (실제 CloudFormation 에서도 그렇다)."""
    if isinstance(node, list):
        return [item for item in (prune(item, conditions) for item in node) if item is not _GONE]
    if not isinstance(node, dict):
        return node
    if set(node) == {"Fn::If"}:
        name, yes, no = node["Fn::If"]
        return prune(yes if conditions[name] else no, conditions)
    if node == {"Ref": "AWS::NoValue"}:
        return _GONE
    out = {}
    for key, item in node.items():
        if isinstance(item, dict) and "Condition" in item and isinstance(item["Condition"], str) \
                and ("Type" in item or "Value" in item) and not conditions[item["Condition"]]:
            continue                                    # 조건이 거짓인 리소스 · 출력
        value = prune(item, conditions)
        if value is not _GONE:
            out[key] = value
    return out


def imports_of(node, values: dict, found: set | None = None) -> set:
    """템플릿 어디에 있든 Fn::ImportValue 가 읽는 Export 이름."""
    found = set() if found is None else found
    if isinstance(node, dict):
        for name, item in node.items():
            if name == "Fn::ImportValue":
                found.add(evaluate(item, values))
            else:
                imports_of(item, values, found)
    elif isinstance(node, list):
        for item in node:
            imports_of(item, values, found)
    return found


def resolved(template: dict, parameters: dict | None = None) -> dict:
    """파라미터를 넣고 조건을 푼 템플릿의 Resources 와 Outputs (CloudFormation 이 실제로 만드는 것).

    파라미터는 주지 않으면 기본값(없으면 빈 문자열)이다. 남은 리소스 · 출력의 Condition 표시는 지운다 (참인 조건은
    조건이 없는 것과 같다)."""
    values = {name: spec.get("Default", "") for name, spec in (template.get("Parameters") or {}).items()}
    values.update(parameters or {})
    conditions = conditions_of(template, values)
    out = prune({key: template.get(key) or {} for key in ("Resources", "Outputs")}, conditions)
    for section in out.values():
        for item in section.values():
            if isinstance(item, dict) and isinstance(item.get("Condition"), str):
                del item["Condition"]
    return out


def rules_hold(template: dict, parameters: dict | None = None) -> bool:
    """템플릿의 Rules 가 이 파라미터를 받아들이는지."""
    values = {name: spec.get("Default", "") for name, spec in (template.get("Parameters") or {}).items()}
    values.update(parameters or {})
    for rule in (template.get("Rules") or {}).values():
        if evaluate(rule.get("RuleCondition", True), values):
            if not all(evaluate(assertion["Assert"], values) for assertion in rule["Assertions"]):
                return False
    return True


def references(node, found: set | None = None) -> set:
    """Ref 와 Fn::GetAtt 가 가리키는 논리 이름 (AWS:: 로 시작하는 의사 파라미터는 뺀다)."""
    found = set() if found is None else found
    if isinstance(node, dict):
        for name, item in node.items():
            if name == "Ref" and isinstance(item, str) and not item.startswith("AWS::"):
                found.add(item)
            elif name == "Fn::GetAtt":
                found.add(item[0] if isinstance(item, list) else str(item).split(".", 1)[0])
            else:
                references(item, found)
    elif isinstance(node, list):
        for item in node:
            references(item, found)
    return found
