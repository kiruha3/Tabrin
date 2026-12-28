import re
from .sky_controls import Accessible, Item, fingerprint, item, value_of
from .sky_metrics import mark
from .win_ui import COMError, InputSent, automation, bounds, require, title, uia, wait_for


def find(root, prop, value):
    query = automation.CreatePropertyCondition(prop, value)
    elements = root.FindAll(uia.TreeScope_Descendants, query)
    return [elements.GetElement(i) for i in range(elements.Length)]


def visible_class(root, name):
    return [e for e in find(root, 30012, "class " + name) if not e.CurrentIsOffscreen]


_MEDIA_BACKGROUND = "class Ui::LayerStackWidget::BackgroundWidget"


class MediaTransition(RuntimeError):
    pass


def _media_root(window):
    try:
        window.verify()
        root = automation.ElementFromHandle(window.hwnd)
        require(window.info["app"].casefold() == "telegram.exe" and root
                and root.CurrentClassName == "class MainWindow" and not root.CurrentIsOffscreen
                and root.CurrentProcessId == window.pid
                and root.CurrentNativeWindowHandle in (None, 0, window.hwnd)
                and window.identity and tuple(root.GetRuntimeId() or ()) == window.identity,
                "Основное окно Telegram изменилось")
        return root
    except (COMError, RuntimeError):
        raise RuntimeError("Не удалось подтвердить основное окно Telegram") from None


def _visible_nodes(root, scope):
    nodes = root.FindAll(scope, automation.CreateTrueCondition())
    return [node for index in range(nodes.Length) if not (node := nodes.GetElement(index)).CurrentIsOffscreen]


def _only_media_node(nodes, name, *, sole=False):
    matches = [node for node in nodes if node.CurrentClassName == "class " + name]
    require(len(matches) == 1 and (not sole or len(nodes) == 1),
            "Открыт другой или неоднозначный слой Telegram")
    return matches[0]


def _check_media_transition(window, parents, nodes):
    if len(nodes) > 1 or any(node.CurrentClassName != _MEDIA_BACKGROUND for node in nodes):
        return
    require(all(node.CurrentProcessId == window.pid and not node.CurrentIsPassword
                and tuple(node.GetRuntimeId() or ()) for node in (*parents, *nodes)),
            "Элементы слоя Telegram недоступны")
    raise MediaTransition("Панель медиа ещё закрывается")


def _media_search_wrappers(search, media):
    wrappers = []
    node = search
    media_id = tuple(media.GetRuntimeId() or ())
    for _ in range(16):
        node = automation.RawViewWalker.GetParentElement(node)
        if not node:
            break
        if tuple(node.GetRuntimeId() or ()) == media_id:
            return wrappers
        if node.CurrentClassName == "class Ui::InputField":
            require(len(wrappers) < 2, "Поле поиска в панели медиа неоднозначно")
            wrappers.append(node)
    raise RuntimeError("Поле поиска находится вне панели медиа")


def _media_search_empty(search):
    try:
        value = value_of(search)
        require(not value.CurrentIsReadOnly and isinstance(contents := value.CurrentValue, str),
                "Поле поиска в панели медиа недоступно")
    except (COMError, RuntimeError):
        raise RuntimeError("Поле поиска в панели медиа недоступно") from None
    require(contents == "", "Поле поиска в панели медиа содержит текст")


def blocking_media_close(window):
    try:
        root = _media_root(window)
        stacks = visible_class(root, "Ui::LayerStackWidget")
        if not stacks:
            _media_root(window)
            return None
        require(len(stacks) == 1, "Открыто несколько слоёв Telegram")
        stack = stacks[0]
        ancestors = []
        parent = automation.RawViewWalker.GetParentElement(stack)
        while parent and parent.CurrentClassName == "class Ui::RpWidget":
            require(len(ancestors) < 2, "Слой не принадлежит основному окну Telegram")
            ancestors.append(parent)
            parent = automation.RawViewWalker.GetParentElement(parent)
        require(parent and tuple(parent.GetRuntimeId() or ()) == window.identity,
                "Слой не принадлежит основному окну Telegram")

        children = _visible_nodes(stack, uia.TreeScope_Children)
        background = [node for node in children if node.CurrentClassName == _MEDIA_BACKGROUND]
        parents = (stack, *ancestors)
        if len(children) == len(background) <= 1:
            _check_media_transition(window, parents, _visible_nodes(stack, uia.TreeScope_Descendants))
        layer = _only_media_node(children, "Info::LayerWidget")
        require(len(background) <= 1 and len(children) == len(background) + 1,
                "В Telegram открыт другой слой")
        wrap = _only_media_node(_visible_nodes(layer, uia.TreeScope_Children), "Info::WrapWidget", sole=True)
        children = _visible_nodes(wrap, uia.TreeScope_Children)
        bar = _only_media_node(children, "Info::TopBar")
        media = _only_media_node(children, "Info::Media::Widget")
        search = _only_media_node(visible_class(media, "Ui::InputField::Inner"), "Ui::InputField::Inner")
        search_wrappers = _media_search_wrappers(search, media)
        buttons = [node for node in _visible_nodes(bar, uia.TreeScope_Descendants)
                   if node.CurrentControlType == uia.UIA_ButtonControlTypeId
                   or node.CurrentClassName == "class Ui::IconButton"]
        require(len(buttons) == 2 and all(node.CurrentControlType == uia.UIA_ButtonControlTypeId
                                         and node.CurrentClassName == "class Ui::IconButton" for node in buttons),
                "Кнопки панели медиа не распознаны")
        names = [node.CurrentName for node in buttons]
        back = [index for index, name in enumerate(names) if name in ("Назад", "Back")]
        close = [index for index, name in enumerate(names) if name in ("Закрыть панель", "Close panel")]
        require(len(back) == 1 and len(close) == 1, "Кнопка закрытия панели медиа не распознана")
        button = buttons[close[0]]
        label = names[close[0]]
        require(search.CurrentControlType == uia.UIA_EditControlTypeId and search.CurrentName in ("Поиск", "Search"),
                "Поле поиска в панели медиа не распознано")
        contents = (layer, wrap, bar, media, search, *search_wrappers, *background, buttons[back[0]], button)
        bound = (*parents, *contents)
        identities = tuple(tuple(node.GetRuntimeId() or ()) for node in bound)
        search_editors = {tuple(node.GetRuntimeId() or ()) for node in (search, *search_wrappers)}
        panels = {node.CurrentClassName: tuple(node.GetRuntimeId() or ()) for node in (layer, wrap, bar, media)}
        layer_id = panels["class Info::LayerWidget"]
        require(all(identities) and len({window.identity, *identities}) == len(bound) + 1
                and all(node.CurrentProcessId == window.pid and node.CurrentIsEnabled
                        and not node.CurrentIsOffscreen and not node.CurrentIsPassword for node in bound),
                "Элементы панели медиа изменились или недоступны")

        _media_search_empty(search)
        rect = bounds(button)
        x, y, right, bottom = window.client_box()
        require(x <= rect[0] < rect[2] <= right and y <= rect[1] < rect[3] <= bottom,
                "Кнопка закрытия вне окна Telegram")
        latest = visible_class(_media_root(window), "Ui::LayerStackWidget")
        require(len(latest) == 1 and tuple(latest[0].GetRuntimeId() or ()) == identities[0],
                "Панель медиа изменилась во время проверки")
        nodes = _visible_nodes(latest[0], uia.TreeScope_Descendants)
        _check_media_transition(window, parents, nodes)
        seen = set()
        for node in nodes:
            identity = tuple(node.GetRuntimeId() or ())
            require(identity and identity not in seen and node.CurrentProcessId == window.pid
                    and not node.CurrentIsPassword, "Элементы панели медиа неоднозначны или недоступны")
            seen.add(identity)
            kind = node.CurrentControlType
            require((kind != uia.UIA_EditControlTypeId or identity in search_editors)
                    and kind not in (uia.UIA_CustomControlTypeId, uia.UIA_WindowControlTypeId,
                                     uia.UIA_DocumentControlTypeId, uia.UIA_ComboBoxControlTypeId,
                                     uia.UIA_SpinnerControlTypeId),
                    "В панели медиа открыт другой диалог или редактор")
            cls = node.CurrentClassName or ""
            require(cls not in ("class Ui::InputField", "class Ui::InputField::Inner") or identity in search_editors,
                    "В панели медиа открыт другой редактор")
            require(cls not in panels or identity == panels[cls], "Открыто несколько панелей Telegram")
            if identity != layer_id:
                require(not node.GetCurrentPropertyValue(uia.UIA_IsDialogPropertyId)
                        and not re.search(r"(?:Layer(?:Stack)?(?:Widget)?|Box(?:Layer|Content|Widget)|"
                                          r"ConfirmBox|GenericBox|Dialog|Popup(?:Menu|Widget)?)$", cls),
                        "В панели медиа открыт другой диалог или редактор")

        require(seen.issuperset(identities[len(parents):])
                and tuple(tuple(node.GetRuntimeId() or ()) for node in bound) == identities
                and button.CurrentName == label and button.CurrentIsEnabled and not button.CurrentIsOffscreen
                and not search.CurrentIsOffscreen and search.CurrentIsEnabled and not search.CurrentIsPassword,
                "Панель медиа изменилась во время проверки")
        _media_search_empty(search)
        try:
            window.verify()
        except (COMError, RuntimeError):
            raise RuntimeError("Не удалось подтвердить основное окно Telegram") from None
        digest = fingerprint(repr((window.hwnd, window.pid, window.identity, identities, "")))
        return button, Item("button", label, identities[-1], rect, label, "dismiss_layer", False, digest)
    except COMError:
        raise RuntimeError("Не удалось прочитать слой Telegram") from None


def message_editors(window):
    return [e for e in visible_class(window.root, "Ui::InputField::Inner")
            if (e.CurrentName or "").rstrip(".… ").casefold() in ("сообщение", "message")
            and not e.CurrentIsPassword and e.CurrentProcessId == window.pid]


def dialog_panel(window):
    panels = visible_class(window.root, "Dialogs::Widget")
    nested = {tuple(child.GetRuntimeId()) for panel in panels for child in visible_class(panel, "Dialogs::Widget")}
    primary = [panel for panel in panels if tuple(panel.GetRuntimeId()) not in nested]
    require(len(primary) == 1, "Не удалось определить основной список чатов Telegram")
    return primary[0]


def primary_controls(panel, name):
    nested = {tuple(e.GetRuntimeId()) for child in visible_class(panel, "Dialogs::Widget")
              for e in visible_class(child, name)}
    return [e for e in visible_class(panel, name) if tuple(e.GetRuntimeId()) not in nested]


def search_field(window, optional=False):
    panel = dialog_panel(window)
    fields = [e for e in primary_controls(panel, "Ui::InputField::Inner")
              if e.CurrentControlType == 50004 and e.CurrentName.casefold() in ("поиск", "search")
              and e.CurrentIsEnabled and not e.CurrentIsPassword and e.CurrentProcessId == window.pid]
    if not fields and optional:
        return panel, None, None
    require(len(fields) == 1, "Поле поиска чатов не определено")
    field = fields[0]
    value = field.GetCurrentPattern(uia.UIA_ValuePatternId).QueryInterface(uia.IUIAutomationValuePattern)
    return panel, field, value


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
    lists = primary_controls(panel, "Dialogs::InnerWidget")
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


def history_tail(window):
    panels = visible_class(window.root, "HistoryView::ListWidget")
    if len(panels) != 1 or panels[0].CurrentProcessId != window.pid:
        return None
    panel = panels[0]
    last = automation.RawViewWalker.GetLastChildElement(panel)
    if not last or last.CurrentControlType != 50007 or last.CurrentIsOffscreen or last.CurrentProcessId != window.pid:
        return None
    return tuple(panel.GetRuntimeId()), tuple(last.GetRuntimeId()), last


def saved_account(caption, contact):
    chat, separator, account = caption.partition(" @ ")
    if separator and normalized(chat) == contact and contact in {"избранное", "saved messages"}:
        return normalized(re.sub(r"\s+\([0-9]+\)$", "", account)) or None
    return None


def message_parts(label):
    parts = label.splitlines()
    if len(parts) in (4, 5) and parts[0] in ("Просмотрено", "Не просмотрено") and parts[1] == "Меня":
        if len(parts) == 5 and not re.fullmatch(r"Реакции: [^\r\n]+", parts[4]):
            return None
        return parts[1:4]
    return parts if len(parts) == 3 else None


def message_matches(label, text, saved):
    parts = message_parts(label)
    if not parts or parts[1] != text:
        return False
    direction = r"(?:Отправлено(?: изменено)? в|Sent at)"
    if saved:
        if normalized(parts[0]) != saved:
            return False
        direction = r"(?:Отправлено в|Sent at|Получено в|Received at)"
    return bool(re.fullmatch(direction + r" (?:[01]?\d|2[0-3]):[0-5]\d(?: [AP]M)?", parts[2], re.I))


def message_state(node, text, saved):
    label = node.CurrentName or ""
    parts = message_parts(label)
    if not parts or parts[1] != text or (saved and normalized(parts[0]) != saved):
        return "unknown"
    if not saved and re.match(r"(?:Получено в|Received at) ", parts[2], re.I):
        return "unknown"
    status = getattr(node, "CurrentItemStatus", "") or ""
    states = {normalized(s).rstrip(".…") for s in (parts[2], status)}
    if states & {"ошибка отправки", "не отправлено", "не удалось отправить", "failed", "send failed", "not sent"}:
        return "failed"
    if states & {"отправляется", "отправка", "в очереди", "sending", "pending", "queued"}:
        return "pending"
    if message_matches(label, text, saved) and not status.strip():
        return "history"
    return "ambiguous"


def message_observation(window, baseline, text, saved):
    tail = history_tail(window)
    unknown = "unknown", None
    if not tail or tail[0] != baseline[0] or tail[1] == baseline[1]:
        return unknown
    identity, node = tail[1:]
    seen = set()
    candidate = unknown
    for _ in range(8):
        if not identity or identity in seen:
            return unknown
        seen.add(identity)
        state = message_state(node, text, saved)
        if state == "ambiguous":
            return unknown
        if state != "unknown":
            if candidate != unknown:
                return unknown
            candidate = state, identity
        previous = automation.RawViewWalker.GetPreviousSiblingElement(node)
        if not previous:
            return unknown
        identity = tuple(previous.GetRuntimeId())
        if identity == baseline[1]:
            return candidate
        if (previous.CurrentControlType != 50007 or previous.CurrentProcessId != window.pid
                or previous.CurrentIsOffscreen):
            return unknown
        node = previous
    return unknown


def new_message(window, baseline, text, saved):
    state, identity = message_observation(window, baseline, text, saved)
    return identity if state == "history" else None


def send_arrow(image):
    from PIL import Image, ImageChops

    if min(image.size) < 16 or max(image.size) > 256:
        return False
    rgb = image.convert("RGB")
    background = Image.new("RGB", rgb.size, rgb.getpixel((1, 1)))
    r, g, b = ImageChops.difference(rgb, background).split()
    mask = ImageChops.lighter(ImageChops.lighter(r, g), b).point(lambda value: 255 if value > 56 else 0)
    box = mask.getbbox()
    if not box:
        return False
    x0, y0, x1, y1 = box
    if not (.3 <= (x1-x0)/image.width <= .7 and .3 <= (y1-y0)/image.height <= .7):
        return False
    if abs(x0+x1-image.width) > .2*image.width or abs(y0+y1-image.height) > .2*image.height:
        return False
    shape = mask.crop(box).resize((20, 20), Image.Resampling.NEAREST)
    pixels = shape.load()
    def filled(x, y):
        return pixels[x, y] > 0

    for y in (3, 16):
        if not filled(2, y) or filled(12, y):
            return False
    if not all(filled(x, y) for x, y in ((9, 7), (9, 12), (16, 9), (16, 10))):
        return False
    return any(not filled(4, y) and filled(13, y) for y in (9, 10))


def composer_identity(window, editor, button):
    if (button.CurrentControlType != 50000 or button.CurrentProcessId != window.pid
            or not button.GetCurrentPropertyValue(uia.UIA_IsInvokePatternAvailablePropertyId)):
        return None
    parent = automation.ControlViewWalker.GetParentElement
    panel = parent(button)
    field = parent(editor)
    if not panel or not field:
        return None
    container = parent(field)
    chat = parent(panel)
    if (not container or not chat or chat.CurrentClassName != "class HistoryView::ChatWidget"
            or tuple(container.GetRuntimeId()) != tuple(panel.GetRuntimeId())):
        return None
    return tuple(panel.GetRuntimeId()), tuple(chat.GetRuntimeId())


def unnamed_send(window, editor, button):
    identity = composer_identity(window, editor, button)
    if not identity:
        return None
    x, y, right, bottom = bounds(button)
    box, image = window.capture()
    if not (box[0] <= x < right <= box[2] and box[1] <= y < bottom <= box[3]):
        return False
    icon = image.crop((x-box[0], y-box[1], right-box[0], bottom-box[1]))
    if (send_arrow(icon) and bounds(button) == (x, y, right, bottom) and window.client_box() == box
            and composer_identity(window, editor, button) == identity):
        return identity
    return None


class Telegram(Accessible):
    private = True
    send_labels = ("отправить", "send", "отправить сообщение", "send message")

    def current_name(self, window):
        return chat_title(window).strip(" \u200e\u200f")

    def __init__(self):
        self.contact = ""
        self.draft = ""
        self.draft_editor = None
        self.send_owner = None
        self.icon_button = None
        self.baseline = None
        self.submit_caption = None
        self.effect = None
        self.unsent_tail = None

    def draft_field(self, window):
        editors = message_editors(window)
        require(len(editors) == 1, "Поле сообщения изменилось. Отправка отменена")
        self.check_draft(window, editors[0])
        return editors[0]

    def check_draft(self, window, editor):
        require(editor.CurrentProcessId == window.pid and not editor.CurrentIsPassword
                and not editor.CurrentIsOffscreen and tuple(editor.GetRuntimeId()) == self.draft_editor
                and self.draft and value_of(editor).CurrentValue.rstrip("\r\n") == self.draft,
                "Черновик изменился. Отправка отменена")

    def unsent_snapshot(self, window, caption, valid):
        window.verify()
        require(valid() and self.context_key(title(window.hwnd)) == caption
                and normalized(chat_title(window)) == self.contact, "Получатель изменился")
        tail = history_tail(window)
        self.draft_field(window)
        require(valid() and self.context_key(title(window.hwnd)) == caption, "Окно изменилось")
        return tail[:2] if tail else None

    def before_submit(self, window):
        self.effect = None
        self.baseline = None
        self.submit_caption = self.context_key(title(window.hwnd))
        require(self.submit_caption and normalized(chat_title(window)) == self.contact, "Получатель изменился")
        def snapshot():
            require(self.context_key(title(window.hwnd)) == self.submit_caption,
                    "Аккаунт или получатель изменился до отправки")
            try:
                tail = history_tail(window)
            except COMError:
                return None
            return tail[:2] if tail else None

        self.baseline = snapshot() or wait_for(
            snapshot, "Не виден конец истории. Отправка не начиналась, текст остался в поле", 1.5
        )
        require(self.unsent_tail is None or self.baseline == self.unsent_tail,
                "История изменилась во время паузы. Отправка отменена")

    def check_before_submit(self, window):
        require(self.submit_caption and self.context_key(title(window.hwnd)) == self.submit_caption,
                "Аккаунт или получатель изменился до отправки")
        require(self.baseline, "Не удалось проверить историю. Отправка не начиналась")
        tail = history_tail(window)
        require(tail and tail[:2] == self.baseline, "История изменилась перед отправкой. Текст остался в поле")

    def check_submission_state(self, window, button):
        editor = self.draft_field(window)
        require(self.send_owner and composer_identity(window, editor, button) == self.send_owner,
                "Кнопка отправки или диалог изменились")
        self.check_before_submit(window)
        self.check_draft(window, editor)
        name = normalized(button.CurrentName or "")
        require(button.CurrentIsEnabled and not button.CurrentIsOffscreen and not button.CurrentIsPassword
                and (name in self.send_labels or (not name and tuple(button.GetRuntimeId()) == self.icon_button)),
                "Назначение кнопки изменилось. Отправка отменена")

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
        if self.terms and not self.contact and not self.use_current:
            try:
                blocker = blocking_media_close(window)
            except MediaTransition:
                return
            if blocker is not None:
                yield blocker
                return
        panel, field, value = search_field(window, optional=True)
        if field:
            yield field, item(field, "textbox", "Поиск", replaceable="search")
        else:
            for button in primary_controls(panel, "Ui::IconButton"):
                if (button.CurrentControlType == 50000 and button.CurrentProcessId == window.pid
                        and normalized(button.CurrentName or "") in ("поиск", "search")):
                    yield button, item(button, "button", button.CurrentName)
        query = value.CurrentValue.strip() if field else ""
        if query:
            variants = self.terms or (query,)
            rows = [(name, e) for name, e in local_rows(panel)
                    if any(matches_name(name, v) for v in variants)]
            if self.terms or len(rows) == 1:
                for name, element in rows:
                    yield element, item(element, "option", name, public="Личное совпадение с поиском")
        if not self.use_current and (not self.contact or normalized(chat_title(window)) != self.contact):
            return
        editors = message_editors(window)
        if len(editors) != 1:
            return
        editor = editors[0]
        content = value_of(editor).CurrentValue.rstrip("\r\n")
        if not self.draft and (not content or self.use_current):
            yield editor, item(editor, "textbox", "Сообщение в открытом чате", review=True, replaceable="draft")
        if self.draft and content == self.draft:
            require(self.draft_editor and tuple(editor.GetRuntimeId()) == self.draft_editor,
                    "Изменился редактор сообщения. Отправка отменена")
            buttons = visible_class(window.root, "Ui::SendButton")
            if len(buttons) != 1:
                return
            button = buttons[0]
            label = button.CurrentName or ""
            original_button = tuple(button.GetRuntimeId()) if not label else None
            owner = unnamed_send(window, editor, button) if original_button else None
            if owner:
                active = message_editors(window)
                fresh = visible_class(window.root, "Ui::SendButton")
                if (len(active) != 1 or len(fresh) != 1 or tuple(active[0].GetRuntimeId()) != self.draft_editor
                        or tuple(fresh[0].GetRuntimeId()) != original_button
                        or composer_identity(window, active[0], fresh[0]) != owner
                        or value_of(active[0]).CurrentValue.rstrip("\r\n") != self.draft
                        or normalized(fresh[0].CurrentName or "") not in ("", *self.send_labels)):
                    return
                button = fresh[0]
                label = "Отправить"
            if normalized(label) in self.send_labels:
                current_owner = owner or composer_identity(window, editor, button)
                require(current_owner and self.send_owner in (None, current_owner), "Изменился диалог перед отправкой")
                self.send_owner = current_owner
                self.icon_button = original_button if owner else None
                yield button, item(button, "button", label, review=True)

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
        if selected and selected.review and action.action == "click" and self.draft:
            previous = None
            observed = "unknown"
            reported = set()
            caption = self.submit_caption
            saved = saved_account(caption or "", self.contact)
            timeout = "Сообщение не подтверждено в истории. Не повторяйте отправку"

            def note(event):
                if event not in reported:
                    reported.add(event)
                    mark(event)

            def verify_chat():
                window.verify()
                require(valid(), "Задача остановлена")
                require(self.context_key(title(window.hwnd)) == caption and normalized(chat_title(window)) == self.contact,
                        "Получатель изменился")

            def editor_content():
                editors = message_editors(window)
                if len(editors) != 1 or tuple(editors[0].GetRuntimeId()) != self.draft_editor:
                    note("history_editor")
                    return None
                return value_of(editors[0]).CurrentValue.rstrip("\r\n")

            def confirmed():
                nonlocal previous, observed
                last, previous = previous, None
                observed = "unknown"
                verify_chat()
                content = editor_content()
                if content is None:
                    return False
                observed, identity = message_observation(window, self.baseline, self.draft, saved)
                if content and (content != self.draft or observed != "failed"):
                    note("history_draft")
                    return False
                note("history_candidate" if observed == "history" else "history_" + observed)
                if observed == "history" and last == (observed, identity):
                    final_content = editor_content()
                    if final_content is None:
                        return False
                    if final_content:
                        note("history_draft")
                        return False
                previous = observed, identity
                return observed in ("history", "failed") and previous == last

            try:
                require(caption and self.baseline, "Не удалось проверить историю. Не повторяйте отправку")
                wait_for(confirmed, timeout, 8)
                verify_chat()
                require(observed != "failed", "Telegram сообщил об ошибке отправки. Проверьте сообщение в чате. Повтора не было")
            except RuntimeError as error:
                if observed == "pending" and str(error) == timeout and valid():
                    raise InputSent("Telegram ещё отправляет сообщение. Дождитесь результата в чате. Повтора не было") from None
                raise InputSent(str(error)) from None
            self.draft = ""
            self.effect = "history"
            return True
        if selected and selected.review and action.action == "fill":
            recipient = normalized(chat_title(window))
            require(not self.contact or self.contact == recipient, "Получатель изменился. Повтор отключён")
            self.send_owner = None
            self.icon_button = None
            self.draft_editor = selected.runtime
            self.draft = action.text
            self.contact = recipient
            self.use_current = False
        return super().after(window, action, selected, valid)
