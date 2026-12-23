import inspect
import functools
from typing import Any, Callable, Dict


def traced_tool(tool_name: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Wrap a synchronous tool with paired trace events."""

    def decorator(function: Callable[..., Any]) -> Callable[..., Any]:
        # 装饰阶段执行一次：拿到原函数的签名
        signature = inspect.signature(function)

        @functools.wraps(function)
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            try:
                bound_arguments = signature.bind(*args, **kwargs)
                bound_arguments.apply_defaults()
                tool_input: Dict[str, Any] = dict(bound_arguments.arguments)
            except TypeError:
                tool_input = dict(kwargs)

            print(f"[TRACE] tool={tool_name!r} input={tool_input}")

            # 真正调用原函数
            result = function(*args, **kwargs)
            print(f"[TRACE] tool={tool_name!r} output={result!r}")
            return result

        return wrapped

    return decorator


# ---------- 测试 1：普通函数，位置参数 + 默认值 ----------
@traced_tool("add")
def add(a: int, b: int = 10) -> int:
    """Add two numbers."""
    return a + b


# ---------- 测试 2：关键字参数混用 ----------
@traced_tool("format_user")
def format_user(name: str, age: int = 18, *, vip: bool = False) -> str:
    return f"{name} ({age}{', VIP' if vip else ''})"


# ---------- 测试 3：*args / **kwargs 可变参数 ----------
@traced_tool("sum_all")
def sum_all(*numbers: int, scale: int = 1) -> int:
    return sum(numbers) * scale


# ---------- 测试 4：绑定失败（多传了参数），触发 except 分支 ----------
@traced_tool("broken_call")
def two_params_only(x: int, y: int) -> int:
    return x + y


print("=" * 60)
print("测试 1: add(1, 2)        -> 位置参数 + 显式 b")
add(1, 2)

print("-" * 60)
print("测试 1b: add(5)          -> 位置参数 + b 用默认值")
add(5)

print("=" * 60)
print("测试 2: format_user('Tom', 20, vip=True)")
format_user("Tom", 20, vip=True)

print("=" * 60)
print("测试 3: sum_all(1, 2, 3, scale=2)")
sum_all(1, 2, 3, scale=2)

print("=" * 60)
print("测试 4: two_params_only(1, 2, 3)  -> 参数过多，bind 会抛 TypeError")
try:
    two_params_only(1, 2, 3)
except TypeError as e:
    print(f"[CAUGHT] {type(e).__name__}: {e}")

print("=" * 60)
print("元信息检查：")
print("  add.__name__   =", add.__name__)
print("  add.__doc__    =", add.__doc__)
print("  add.__wrapped__=", add.__wrapped__)