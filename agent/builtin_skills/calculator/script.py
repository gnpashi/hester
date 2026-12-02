import ast
import json
import math
import operator
import sys

OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
       ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod, ast.Pow: operator.pow}
UNARY = {ast.UAdd: operator.pos, ast.USub: operator.neg}
FUNCS = {"round": round, "abs": abs, "min": min, "max": max, "sqrt": math.sqrt, "floor": math.floor,
         "ceil": math.ceil}


def ev(node):
    if isinstance(node, ast.Expression):
        return ev(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return node.value
    if isinstance(node, ast.BinOp) and type(node.op) in OPS:
        left, right = ev(node.left), ev(node.right)
        if isinstance(node.op, ast.Pow) and (abs(right) > 100 or abs(left) > 1e6):
            raise ValueError("power too large")
        return OPS[type(node.op)](left, right)
    if isinstance(node, ast.UnaryOp) and type(node.op) in UNARY:
        return UNARY[type(node.op)](ev(node.operand))
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in FUNCS
            and not node.keywords and len(node.args) <= 10):
        return FUNCS[node.func.id](*[ev(a) for a in node.args])
    raise ValueError("only numbers, + - * / // % **, parentheses and " + ", ".join(FUNCS))


data = json.load(sys.stdin)
expr = data.get("expr") if isinstance(data, dict) else data
if not isinstance(expr, str) or not expr.strip() or len(expr) > 500:
    sys.exit('input: {"expr": "340 * 15 / 100"}')
expr = expr.replace(",", "").replace("×", "*").replace("÷", "/").replace("^", "**")
try:
    result = ev(ast.parse(expr.strip(), mode="eval"))
except (SyntaxError, ValueError, TypeError, ZeroDivisionError, OverflowError) as e:
    sys.exit(f"can't calculate {expr!r}: {e}")
if isinstance(result, float) and result.is_integer() and abs(result) < 1e15:
    result = int(result)
elif isinstance(result, float):
    result = round(result, 10)
print(json.dumps({"expr": expr, "result": result}))
