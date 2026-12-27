import re
from .sky_controls import Accessible, item, value_of
from .win_ui import InputSent, automation, bounds, require, title, uia, wait_for


def find(root, prop, value):
    query = automation.CreatePropertyCondition(prop, value)
    elements = root.FindAll(uia.TreeScope_Descendants, query)
    return [elements.GetElement(i) for i in range(elements.Length)]


def visible_class(root, name):
    return [e for e in find(root, 30012, "class " + name) if not e.CurrentIsOffscreen]


def search_field(window):
    panels = visible_class(window.root, "Dialogs::Widget")
    require(len(panels) == 1, "Откройте список чатов в Telegram")
    fields = [e for e in visible_class(panels[0], "Ui::InputField::Inner")
              if e.CurrentControlType == 50004 and e.CurrentName.casefold() in ("поиск", "search")
              and e.CurrentIsEnabled and not e.CurrentIsPassword and e.CurrentProcessId == window.pid]
    require(len(fields) == 1, "Поле поиска чатов не определено")
    field = fields[0]
    value = field.GetCurrentPattern(uia.UIA_ValuePatternId).QueryInterface(uia.IUIAutomationValuePattern)
    return panels[0], field, value


def normalized(text):
    return " ".join(text.strip(" \u200e\u200f").casefold().replace("ё", "е").split())


def personal_name(label):
    first = label.partition(",")[0].strip()
    if normalized(first) in {"канал", "группа", "бот", "форум", "channel", "group", "bot", "forum"}:
        return ""
    return normalized(first)


def latin(text):
    letters = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
                       "a b v g d e e zh z i y k l m n o p r s t u f kh ts ch sh shch - y - e yu ya".split()))
    return "".join(letters.get(c, c) for c in normalized(text))


def matches_name(name, query):
    words = latin(name).replace("x", "ks").split()
    parts = latin(query).replace("x", "ks").split()
    return bool(parts) and all(any(word.startswith(part) for word in words) for part in parts)


def local_rows(panel):
    lists = visible_class(panel, "Dialogs::InnerWidget")
    if len(lists) != 1:
        return []
    _, top, _, bottom = bounds(lists[0])
    rows = []
    previous = top
    for option in find(lists[0], 30003, 50007):
        _, y, _, end = bounds(option)
        if y > previous + 4 or y < top or end > bottom:
            break
        if not automation.ControlViewWalker.GetFirstChildElement(option):
            break
        previous = end
        label = personal_name(option.CurrentName or "")
        if label:
            rows.append((option.CurrentName.partition(",")[0].strip(" \u200e\u200f"), option))
    return rows


def chat_title(window):
    return re.split(r" @ | – | — ", title(window.hwnd), maxsplit=1)[0].strip()


class Telegram(Accessible):
    private = True

    def current_name(self, window):
        return chat_title(window).strip(" \u200e\u200f")

    def __init__(self):
        self.contact = ""
        self.draft = ""

    def context_key(self, caption):
        if " @ " in caption:
            return re.sub(r"\s+\([0-9]+\)$", "", caption)
        return caption

    def review_target(self, window, caption):
        return re.split(r" @ | – | — ", caption, maxsplit=1)[0].strip()

    def verify_choice(self, window, item, options):
        name = normalized(item.label)
        require(name != normalized(chat_title(window)) and
                sum(normalized(entry.label) == name for entry in options) == 1,
                "Нельзя различить одноимённые чаты по заголовку. Откройте нужный чат вручную")

    def items(self, window):
        panel, field, value = search_field(window)
        yield field, item(field, "textbox", "Поиск", replaceable="search")
        query = value.CurrentValue.strip()
        if query:
            variants = self.terms or (query,)
            rows = [(name, e) for name, e in local_rows(panel)
                    if any(matches_name(name, v) for v in variants)]
            if self.terms or len(rows) == 1:
                for name, element in rows:
                    yield element, item(element, "option", name, public="Личное совпадение с поиском")
        if not self.use_current and (not self.contact or normalized(chat_title(window)) != self.contact):
            return
        editors = [e for e in visible_class(window.root, "Ui::InputField::Inner")
                   if (e.CurrentName or "").rstrip(".… ").casefold() in ("сообщение", "message")
                   and not e.CurrentIsPassword and e.CurrentProcessId == window.pid]
        if len(editors) != 1:
            return
        editor = editors[0]
        content = value_of(editor).CurrentValue.rstrip("\r\n")
        if not self.draft and (not content or self.use_current):
            yield editor, item(editor, "textbox", "Сообщение в открытом чате", review=True, replaceable="draft")
        if self.draft and content == self.draft:
            for button in visible_class(window.root, "Ui::SendButton"):
                if normalized(button.CurrentName or "") in ("отправить", "send", "отправить сообщение", "send message"):
                    yield button, item(button, "button", button.CurrentName, review=True)

    def after(self, window, action, selected, valid):
        if selected and selected.role == "option":
            def opened():
                window.verify()
                require(valid(), "Задача остановлена")
                return normalized(chat_title(window)) == normalized(selected.label)

            try:
                wait_for(opened, "Заголовок переписки не подтверждён", 1.5)
            except RuntimeError as error:
                raise InputSent(str(error)) from None
            self.contact = normalized(selected.label)
            self.use_current = False
            self.draft = ""
            return True
        if selected and selected.review and action.action == "fill":
            self.draft = action.text
            self.contact = normalized(chat_title(window))
            self.use_current = False
        return super().after(window, action, selected, valid)
