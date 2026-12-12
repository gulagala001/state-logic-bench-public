from contract import Ask, Card, Presence, Reply


class Inbox:
    def __init__(self, parent: dict[str, str | None], saved: str | None = None):
        pass

    def receive(self, notice: Ask | Reply | Presence) -> None:
        raise NotImplementedError

    def screen(self, viewer: str) -> dict[str, Card]:
        raise NotImplementedError

    def click(self, viewer: str, button: str) -> bool:
        raise NotImplementedError

    def report(self, lead: str) -> dict[str, str] | None:
        raise NotImplementedError

    def save(self) -> str:
        raise NotImplementedError
