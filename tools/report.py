"""setup の処理が利用者に伝える行の出し先。端末ではそのまま表示する。Slack などから呼ぶときは
`capture()` で集める(呼んだスレッドの分だけ)。"""
import contextlib
import contextvars

_SINK: contextvars.ContextVar = contextvars.ContextVar("setup_report", default=None)


def report(message: str = "") -> None:
    sink = _SINK.get()
    if sink is None:
        print(message)
    else:
        sink.append(message)


@contextlib.contextmanager
def capture():
    """この中の report() を、返すリストに集める。"""
    lines: list = []
    token = _SINK.set(lines)
    try:
        yield lines
    finally:
        _SINK.reset(token)
