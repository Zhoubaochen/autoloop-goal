"""Mock 通知守护进程（仅用于验证）：注册 org.freedesktop.Notifications，
收到 Notify 后 0.5 秒模拟用户点击第一个动作按钮（发 ActionInvoked 信号）。"""
import asyncio

from dbus_next.aio import MessageBus
from dbus_next.service import ServiceInterface, method, signal


class NotifyMock(ServiceInterface):
    def __init__(self):
        super().__init__("org.freedesktop.Notifications")
        self._nid = 0
        self._action_sig = (0, "")
        self._closed_sig = (0, 0)

    @signal()
    def ActionInvoked(self) -> "us":
        return [self._action_sig[0], self._action_sig[1]]

    @signal()
    def NotificationClosed(self) -> "uu":
        return [self._closed_sig[0], self._closed_sig[1]]

    @method()
    def Notify(self, app_name: "s", replaces_id: "u", app_icon: "s",
               summary: "s", body: "s", actions: "as", hints: "a{sv}",
               timeout: "i") -> "u":
        self._nid += 1
        print(f"MOCK: summary={summary!r} actions={actions} timeout={timeout}", flush=True)
        key = actions[0] if actions else "open"
        asyncio.get_event_loop().call_later(0.5, self._click, self._nid, key)
        return self._nid

    def _click(self, nid, key):
        print(f"MOCK: 模拟点击按钮 action={key!r}", flush=True)
        self._action_sig = (nid, key)
        self.ActionInvoked()


async def main():
    bus = await MessageBus().connect()
    bus.export("/org/freedesktop/Notifications", NotifyMock())
    await bus.request_name("org.freedesktop.Notifications")
    print("MOCK daemon 就绪", flush=True)
    await asyncio.get_event_loop().create_future()  # 保持运行


asyncio.run(main())
