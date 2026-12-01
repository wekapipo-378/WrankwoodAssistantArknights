"""Safe AST-whitelisted condition analyzer and evaluator.

Zero Win32 / OpenCV / IO dependencies.
"""

from __future__ import annotations

import ast
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Literal

ConditionStage = Literal["always", "pre_select", "unit_panel"]

PRE_SELECT_VARS: frozenset[str] = frozenset(
    {
        "frame",
        "cost",
        "deploy_left",
        "speed",
        "bullet",
        "neg_cost",
        "prev_ok",
        "results",
    }
)

UNIT_PANEL_VARS: frozenset[str] = frozenset(
    {
        "hp_cur",
        "hp_max",
        "attack",
        "defense",
        "resist",
        "block",
        "selected_name",
    }
)

ALLOWED_VARS: frozenset[str] = PRE_SELECT_VARS | UNIT_PANEL_VARS
RIGHT_OCR_VARS: frozenset[str] = frozenset({"cost", "deploy_left"})
LEFT_OCR_VARS: frozenset[str] = UNIT_PANEL_VARS

ALLOWED_FUNCS: dict[str, Callable[..., Any]] = {
    "abs": abs,
    "min": min,
    "max": max,
    "int": int,
    "float": float,
    "bool": bool,
}

MAX_EXPR_LEN = 1000
MAX_AST_NODES = 256

_ALLOWED_BINOPS = (
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.Div,
    ast.FloorDiv,
    ast.Mod,
)
_ALLOWED_UNARYOPS = (ast.Not, ast.UAdd, ast.USub)
_ALLOWED_BOOLOPS = (ast.And, ast.Or)
_ALLOWED_CMPOPS = (
    ast.Eq,
    ast.NotEq,
    ast.Lt,
    ast.LtE,
    ast.Gt,
    ast.GtE,
    ast.In,
    ast.NotIn,
    ast.Is,
    ast.IsNot,
)
_ORDERED_CMPOPS = (ast.Lt, ast.LtE, ast.Gt, ast.GtE)
_ALLOWED_CONST_TYPES = (bool, int, float, str, type(None))


class ConditionError(ValueError):
    """Raised when a condition expression fails syntax, whitelist, or variable validation."""


@dataclass(frozen=True)
class ConditionAnalysis:
    expr: str
    variables: frozenset[str]
    stage: ConditionStage
    needs_right_ocr: bool
    needs_left_ocr: bool


class _EvalAbort(Exception):
    """Internal abort when a runtime value cannot participate in an operation."""


def _validate_ast(root: ast.Expression) -> frozenset[str]:
    used_vars: set[str] = set()
    node_count = 0

    def visit(node: ast.AST) -> None:
        nonlocal node_count
        node_count += 1
        if node_count > MAX_AST_NODES:
            raise ConditionError("Condition expression is too complex")

        if isinstance(node, ast.Expression):
            visit(node.body)
            return

        if isinstance(node, ast.Constant):
            if type(node.value) not in _ALLOWED_CONST_TYPES:
                raise ConditionError(
                    f"Unsupported constant type: {type(node.value).__name__}"
                )
            return

        if isinstance(node, ast.Name):
            if not isinstance(node.ctx, ast.Load):
                raise ConditionError(f"Unsupported name context for {node.id!r}")
            if node.id not in ALLOWED_VARS:
                raise ConditionError(f"Unknown or disallowed variable: {node.id!r}")
            used_vars.add(node.id)
            return

        if isinstance(node, ast.BoolOp):
            if not isinstance(node.op, _ALLOWED_BOOLOPS):
                raise ConditionError(f"Disallowed boolean operator: {type(node.op).__name__}")
            for val in node.values:
                visit(val)
            return

        if isinstance(node, ast.UnaryOp):
            if not isinstance(node.op, _ALLOWED_UNARYOPS):
                raise ConditionError(f"Disallowed unary operator: {type(node.op).__name__}")
            visit(node.operand)
            return

        if isinstance(node, ast.BinOp):
            if not isinstance(node.op, _ALLOWED_BINOPS):
                raise ConditionError(f"Disallowed binary operator: {type(node.op).__name__}")
            visit(node.left)
            visit(node.right)
            return

        if isinstance(node, ast.Compare):
            visit(node.left)
            for op, comp in zip(node.ops, node.comparators):
                if not isinstance(op, _ALLOWED_CMPOPS):
                    raise ConditionError(f"Disallowed comparison operator: {type(op).__name__}")
                visit(comp)
            return

        if isinstance(node, ast.IfExp):
            visit(node.test)
            visit(node.body)
            visit(node.orelse)
            return

        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            if not isinstance(node.ctx, ast.Load):
                raise ConditionError("Disallowed container context")
            for elt in node.elts:
                visit(elt)
            return

        if isinstance(node, ast.Subscript):
            if not isinstance(node.ctx, ast.Load):
                raise ConditionError("Disallowed subscript context")
            if isinstance(node.slice, ast.Slice):
                raise ConditionError("Slicing is not allowed in condition expressions")
            visit(node.value)
            visit(node.slice)
            return

        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in ALLOWED_FUNCS:
                raise ConditionError("Disallowed function call in condition expression")
            if node.keywords:
                raise ConditionError("Keyword arguments are not allowed in condition calls")
            func_name = node.func.id
            if func_name == "abs" and len(node.args) != 1:
                raise ConditionError("abs() takes exactly 1 argument")
            if func_name in ("min", "max") and len(node.args) < 1:
                raise ConditionError(f"{func_name}() requires at least 1 argument")
            for arg in node.args:
                if isinstance(arg, ast.Starred):
                    raise ConditionError("Starred arguments are not allowed")
                visit(arg)
            return

        raise ConditionError(f"Disallowed syntax element: {type(node).__name__}")

    visit(root)
    return frozenset(used_vars)


@lru_cache(maxsize=256)
def _compile_condition(text: str) -> tuple[ast.Expression, frozenset[str]]:
    if len(text) > MAX_EXPR_LEN:
        raise ConditionError(f"Condition expression exceeds max length ({MAX_EXPR_LEN})")
    try:
        tree = ast.parse(text, mode="eval")
    except SyntaxError as exc:
        raise ConditionError(f"Invalid condition syntax: {exc.msg}") from exc
    variables = _validate_ast(tree)
    return tree, variables


def _eval_node(node: ast.AST, env: dict[str, Any]) -> Any:
    if isinstance(node, ast.Expression):
        return _eval_node(node.body, env)

    if isinstance(node, ast.Constant):
        return node.value

    if isinstance(node, ast.Name):
        return env.get(node.id, None)

    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And):
            result: Any = True
            for val in node.values:
                result = _eval_node(val, env)
                if not result:
                    return result
            return result
        if isinstance(node.op, ast.Or):
            result = False
            for val in node.values:
                result = _eval_node(val, env)
                if result:
                    return result
            return result
        raise ConditionError(f"Unsupported BoolOp: {type(node.op).__name__}")

    if isinstance(node, ast.UnaryOp):
        operand = _eval_node(node.operand, env)
        if isinstance(node.op, ast.Not):
            return not operand
        if isinstance(node.op, ast.UAdd):
            return +operand
        if isinstance(node.op, ast.USub):
            return -operand
        raise ConditionError(f"Unsupported UnaryOp: {type(node.op).__name__}")

    if isinstance(node, ast.BinOp):
        left = _eval_node(node.left, env)
        right = _eval_node(node.right, env)
        if isinstance(node.op, ast.Add):
            return left + right
        if isinstance(node.op, ast.Sub):
            return left - right
        if isinstance(node.op, ast.Mult):
            return left * right
        if isinstance(node.op, ast.Div):
            return left / right
        if isinstance(node.op, ast.FloorDiv):
            return left // right
        if isinstance(node.op, ast.Mod):
            return left % right
        raise ConditionError(f"Unsupported BinOp: {type(node.op).__name__}")

    if isinstance(node, ast.Compare):
        left = _eval_node(node.left, env)
        for op, comp in zip(node.ops, node.comparators):
            right = _eval_node(comp, env)
            if isinstance(op, _ORDERED_CMPOPS) and (left is None or right is None):
                return False
            if isinstance(op, ast.Eq):
                ok = left == right
            elif isinstance(op, ast.NotEq):
                ok = left != right
            elif isinstance(op, ast.Lt):
                ok = left < right
            elif isinstance(op, ast.LtE):
                ok = left <= right
            elif isinstance(op, ast.Gt):
                ok = left > right
            elif isinstance(op, ast.GtE):
                ok = left >= right
            elif isinstance(op, ast.In):
                ok = False if right is None else (left in right)
            elif isinstance(op, ast.NotIn):
                ok = True if right is None else (left not in right)
            elif isinstance(op, ast.Is):
                ok = left is right
            elif isinstance(op, ast.IsNot):
                ok = left is not right
            else:
                raise ConditionError(f"Unsupported Compare op: {type(op).__name__}")
            if not ok:
                return False
            left = right
        return True

    if isinstance(node, ast.IfExp):
        cond = _eval_node(node.test, env)
        return _eval_node(node.body if cond else node.orelse, env)

    if isinstance(node, ast.Tuple):
        return tuple(_eval_node(e, env) for e in node.elts)

    if isinstance(node, ast.List):
        return [_eval_node(e, env) for e in node.elts]

    if isinstance(node, ast.Set):
        return {_eval_node(e, env) for e in node.elts}

    if isinstance(node, ast.Subscript):
        container = _eval_node(node.value, env)
        key = _eval_node(node.slice, env)
        if container is None:
            return None
        if isinstance(container, dict):
            return container.get(key, None)
        if (
            isinstance(container, (list, tuple))
            and isinstance(key, int)
            and not isinstance(key, bool)
        ):
            if -len(container) <= key < len(container):
                return container[key]
            return None
        raise _EvalAbort("Unsupported subscript container")

    if isinstance(node, ast.Call):
        assert isinstance(node.func, ast.Name)
        func = ALLOWED_FUNCS[node.func.id]
        args = [_eval_node(a, env) for a in node.args]
        return func(*args)

    raise ConditionError(f"Unsupported AST node: {type(node).__name__}")


def analyze_condition(expr: str | None) -> ConditionAnalysis:
    """Validate and classify a condition expression into pre_select vs unit_panel stage."""
    if expr is None or not expr.strip():
        return ConditionAnalysis(
            expr="",
            variables=frozenset(),
            stage="always",
            needs_right_ocr=False,
            needs_left_ocr=False,
        )
    text = expr.strip()
    _, variables = _compile_condition(text)
    needs_right = bool(variables & RIGHT_OCR_VARS)
    needs_left = bool(variables & LEFT_OCR_VARS)
    stage: ConditionStage = "unit_panel" if needs_left else "pre_select"
    return ConditionAnalysis(
        expr=text,
        variables=variables,
        stage=stage,
        needs_right_ocr=needs_right,
        needs_left_ocr=needs_left,
    )


def validate_condition(expr: str | None) -> None:
    """Validate a condition expression, raising ConditionError if invalid or unsafe."""
    analyze_condition(expr)


def evaluate_condition(expr: str | None, env: dict[str, Any]) -> bool:
    """Safely evaluate a validated condition expression against runtime env."""
    if expr is None or not expr.strip():
        return True
    tree, _ = _compile_condition(expr.strip())
    try:
        return bool(_eval_node(tree, env))
    except (_EvalAbort, ZeroDivisionError, TypeError, ValueError, OverflowError):
        return False
