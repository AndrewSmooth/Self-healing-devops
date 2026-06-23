from abc import ABC, abstractmethod
from dataclasses import dataclass, field


@dataclass
class FileSnapshot:
    path: str
    content: str


@dataclass
class PreviousAttempt:
    """Сводка по неудачной предыдущей итерации, передаётся модели на текущей.

    Используется чтобы модель не повторяла уже пробованные правки и видела,
    к чему они привели. Текстовый build_log_tail обрезается до короткой
    выжимки — полная история сбоев иначе раздувает контекст и стоимость.
    """
    iter_no: int
    changed_paths: list[str]
    rationale: str
    build_log_tail: str


@dataclass
class FixRequest:
    error_category: str
    error_log: str
    files: list[FileSnapshot]
    project_tree: str
    pom_xml: str | None = None
    extra_context: dict = field(default_factory=dict)
    previous_attempts: list[PreviousAttempt] = field(default_factory=list)
    # Список доступных модели файлов, используется агент-провайдером.
    # Для single-turn провайдеров это поле игнорируется, они работают по `files`.
    # В агент-режиме на стартовом запросе модели показывается список путей с
    # размерами, и она сама выбирает что прочитать через tool `read_file`.
    # Размер хранится в *символах* исходника — не в токенах: оценка токенов
    # требует токенизатора, который у каждого провайдера свой; делить
    # символы на 4 для грубой оценки модель умеет сама.
    available_files: list[tuple[str, int]] = field(default_factory=list)
    # Корень рабочей копии репозитория. Нужен агент-режиму, чтобы читать
    # файлы из available_files которые не были предзагружены в `files`
    # (для не-D4J категорий парсер часто не находит seed_files, и без
    # workspace_root агент остался бы слепым).
    workspace_root: str | None = None


@dataclass
class Edit:
    """Search/replace блок в стиле Aider/Cline.

    Применяется как точная подстрока. Поле search должно встречаться в файле
    РОВНО один раз: если 0 — это ошибка модели (скопировала неточно); если
    больше одного — это тоже ошибка (модель должна была расширить контекст
    до уникального). Это правило гарантирует, что замена идёт в нужном
    месте, а не там, где случайно совпало.
    """
    search: str
    replace: str


@dataclass
class FilePatch:
    """Изменение файла в одном из двух форматов: полная замена или edits.

    Гибридный формат: модель сама выбирает, какой использовать.

    Полная замена (new_content) — надёжна, проста, но дорога: модель платит
    за каждый токен выходного файла. Используется по умолчанию (edit_mode=False
    у провайдера) и всегда, когда у модели не было сжатой схемы вывода.

    edits — список search/replace правок. Дешевле на 5-10× в output для
    типичных багфиксов (1-5 строк), но требует от модели аккуратного
    копирования контекста. Используется когда у провайдера edit_mode=True
    и сама модель решила вернуть edits вместо new_content.

    Поля new_content и edits взаимоисключающие: если оба заполнены, применяется
    edits (как более явное намерение модели). Если оба пусты — это пустой
    патч, runner запишет такую итерацию как неудачу.
    """
    path: str
    rationale: str
    new_content: str = ""
    edits: list[Edit] = field(default_factory=list)


@dataclass
class FixResponse:
    patches: list[FilePatch]
    rationale: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    model: str
    # Providers that bill in RUB (AITunnel, Yandex Cloud) fill cost_rub instead of cost_usd.
    # Direct US/EU providers (anthropic, gemini, openai) leave it at 0.
    cost_rub: float = 0.0


class LLMProvider(ABC):
    name: str
    model: str

    @abstractmethod
    async def propose_fix(self, request: FixRequest) -> FixResponse: ...

    def reset(self) -> None:
        """Сброс per-case состояния провайдера.

        По умолчанию — no-op (большинство провайдеров статусa между вызовами
        не хранят). Композитные провайдеры (см. CascadingProvider)
        переопределяют для сброса собственных счётчиков между кейсами.

        Runner вызывает этот метод в начале каждого run_case.
        """
        return
