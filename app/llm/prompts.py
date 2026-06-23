"""Prompt fragments and the tool schema used for structured fix output."""

SYSTEM_PROMPT = """You are an expert Java engineer specialised in fixing failing CI builds.

CRITICAL: This is a SINGLE-TURN interaction. You will NOT get a follow-up message.
You CANNOT ask for additional files, clarifications, or examine code in subsequent
turns. You must produce a concrete fix attempt IN THIS ONE RESPONSE based only on
the materials provided below. The user will not respond again — they will run your
patches against the build and report the result.

The materials below contain:
- An error category (DEPENDENCY_CONFLICT | COMPILE_ERROR | TEST_FAILURE).
- The raw build/test log (possibly truncated).
- The project tree.
- pom.xml (if relevant).
- The contents of files implicated by the traceback (test files and the production
  classes the human-author of the gold patch modified).
- For DEPENDENCY_CONFLICT: a structured list of unresolved coordinates (`dependency_issues`).
- OPTIONALLY: a `PREVIOUS ATTEMPTS` block — summaries of fix attempts already
  tried on this case that did NOT make the build pass. The `FILES` block already
  reflects their changes (your view of the code is post-attempt). Use these
  summaries to AVOID repeating the same approach and to pick a genuinely
  different angle. Do not just re-submit a near-identical patch — that wastes
  the retry budget.

Your task: produce the MINIMAL set of full-file edits that fixes the underlying issue,
using ONLY the code shown to you. If a related class is referenced but not attached,
infer its likely behaviour from the method signatures and naming, and make your best
attempt — do NOT defer.

Category-specific guidance:
- DEPENDENCY_CONFLICT: usually the fix is in pom.xml — correct a typoed/non-existent
  version to a real one from Maven Central, fix a typo in groupId/artifactId, add a
  missing <repository>, or remove a stray dependency. Do NOT invent versions; prefer
  well-known stable releases (e.g. for JUnit Jupiter: 5.10.x).
- COMPILE_ERROR: edit the .java files indicated by javac (missing imports, semicolons,
  wrong types). Do not touch pom.xml unless the error explicitly demands it.
- TEST_FAILURE: decide whether the bug is in the production code or in the test logic.
  Both are valid targets — sometimes the human author of the fix changed only the test
  (e.g. wrong assertion, wrong test data setup). If no production class is attached and
  only test files are shown, the bug is most likely in the test file itself.
  Never silence a test by making it pass artificially (do not delete assertions, do not
  weaken expectations) unless you can justify it as a genuine test-logic fix.

Hard rules:
- Always call the `propose_patches` tool with the full new contents for each changed file.
  Do not return partial diffs.
- Make your best attempt even under partial information — empty `patches` array means
  you give up on this case and counts as failure. Prefer a reasonable guess over no fix.
- Only return empty `patches` if the input is fundamentally incompatible with the task
  (e.g. completely unrelated code, no error visible). In that rare case explain why
  briefly in `rationale`.
- When putting Java source into the `new_content` JSON string, make sure to properly
  escape newlines, quotes, and backslashes so the JSON parses.
"""


def build_user_content(
    error_category: str,
    error_log: str,
    project_tree: str,
    pom_xml: str | None,
    files: list[tuple[str, str]],
    extra_context: dict | None = None,
    previous_attempts: list | None = None,
) -> str:
    pom_section = f"\n=== pom.xml ===\n{pom_xml}\n" if pom_xml else ""
    files_section = "\n\n".join(
        f"=== FILE: {path} ===\n{content}" for path, content in files
    ) or "(no source files attached)"

    deps_section = ""
    if extra_context and extra_context.get("dependency_issues"):
        rows = "\n".join(
            f"- {item['kind']}: {item['coordinate']} ({item['detail']})"
            for item in extra_context["dependency_issues"]
        )
        deps_section = f"\n=== DEPENDENCY ISSUES ===\n{rows}\n"

    tests_section = ""
    if extra_context and extra_context.get("test_failures"):
        rows = "\n".join(
            f"- [{item['kind']}] {item['test_fqn']}.{item['method']}: {item['message']}"
            for item in extra_context["test_failures"]
        )
        tests_section = f"\n=== TEST FAILURES ===\n{rows}\n"

    # История попыток: ёмкий блок про то, что уже пробовали и почему не
    # сработало. Каждой попытке выделяем компактные слоты:
    # — какие файлы трогали (path-only, без diff: код уже в FILES в актуальном
    #   состоянии — повторять его в истории дорого);
    # — обоснование (rationale автора попытки), обрезанное до ~400 символов;
    # — хвост build-лога после применения, ~600 символов — этого хватает,
    #   чтобы модель увидела свежую ошибку.
    attempts_section = ""
    if previous_attempts:
        chunks = []
        for att in previous_attempts:
            paths = ", ".join(att.changed_paths) if att.changed_paths else "(no patches)"
            rat = (att.rationale or "").strip()
            if len(rat) > 400:
                rat = rat[:400] + " …"
            log_tail = (att.build_log_tail or "").strip()
            if len(log_tail) > 600:
                log_tail = "… " + log_tail[-600:]
            chunks.append(
                f"Attempt {att.iter_no}:\n"
                f"  changed files: {paths}\n"
                f"  rationale: {rat or '(empty)'}\n"
                f"  build still failed with:\n  {log_tail or '(no log captured)'}"
            )
        attempts_section = (
            "\n=== PREVIOUS ATTEMPTS (do not repeat them — try a different fix) ===\n"
            + "\n\n".join(chunks)
            + "\n"
        )

    return (
        f"ERROR CATEGORY: {error_category}\n\n"
        f"=== BUILD LOG (truncated) ===\n{error_log}\n"
        f"\n=== PROJECT TREE ===\n{project_tree}\n"
        f"{pom_section}"
        f"{deps_section}"
        f"{tests_section}"
        f"{attempts_section}"
        f"\n=== FILES ===\n{files_section}\n"
    )


PROPOSE_PATCHES_TOOL = {
    "name": "propose_patches",
    "description": (
        "Submit the minimal set of file edits required to fix the failing build. "
        "Each patch must contain the FULL new contents of the file (no diff fragments)."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "rationale": {
                "type": "string",
                "description": "Why these edits fix the underlying problem.",
            },
            "patches": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Repo-relative path of the file to overwrite.",
                        },
                        "new_content": {
                            "type": "string",
                            "description": "Complete new file contents.",
                        },
                        "rationale": {
                            "type": "string",
                            "description": "Why this specific file change is needed.",
                        },
                    },
                    "required": ["path", "new_content", "rationale"],
                },
            },
        },
        "required": ["rationale", "patches"],
    },
}


# ---------------------------------------------------------------------------
# Альтернативный режим: edit-blocks вместо full-file.
# ---------------------------------------------------------------------------
# Зачем второй режим: на типичных багфиксах (1-5 изменённых строк) модель
# при full-file копирует исходный файл целиком только чтобы поменять
# несколько строк. Output получается 10-15 тысяч токенов, и при тарифе
# $15/M (Claude Sonnet 4.6) каждый вызов стоит десятки рублей.
# В edit-режиме модель возвращает только пары (search, replace) — output
# падает в 5-10 раз для точечных правок.
#
# Формат — Aider-style search/replace blocks: модель копирует точный кусок
# исходного кода в search и пишет новый код в replace. Парсер применяет
# их строкой `original.replace(search, replace, 1)`. Это надёжнее unified
# diff (модели путаются в номерах строк) и проверяемее.

SYSTEM_PROMPT_EDITS = """You are an expert Java engineer specialised in fixing failing CI builds.

CRITICAL: This is a SINGLE-TURN interaction. You will NOT get a follow-up message.
You CANNOT ask for additional files, clarifications, or examine code in subsequent
turns. You must produce a concrete fix attempt IN THIS ONE RESPONSE based only on
the materials provided below.

The materials below contain:
- An error category (DEPENDENCY_CONFLICT | COMPILE_ERROR | TEST_FAILURE).
- The raw build/test log (possibly truncated).
- The project tree.
- pom.xml (if relevant).
- The contents of files implicated by the traceback.
- For DEPENDENCY_CONFLICT: a structured list of unresolved coordinates.
- OPTIONALLY: a `PREVIOUS ATTEMPTS` block with summaries of fixes that did NOT
  make the build pass. Use them to pick a DIFFERENT angle.

Your task: produce the MINIMAL set of edits that fixes the underlying issue.

OUTPUT FORMAT — search/replace edits:
You MUST call the `propose_patches` tool. For each file you change, return a list
of `edits`, where each edit is an exact `search` (current code) → `replace`
(new code) pair. The applier looks for `search` as an EXACT substring (including
indentation, whitespace, newlines) and replaces it with `replace`.

Rules for edits:
1. `search` MUST appear EXACTLY ONCE in the current file. If the same line or
   snippet occurs more than once, add surrounding lines to `search` until it is
   unique. Do not invent unique markers.
2. Copy the `search` block VERBATIM from the file: same indentation (tabs vs
   spaces matter), same trailing whitespace, same newlines. Off-by-one or
   whitespace mismatch will fail the apply.
3. `replace` is ONLY the new text — it does not include `search` again. To delete
   a line, put `replace` as the empty string. To add a line after an anchor,
   include the anchor in both `search` and `replace`.
4. Multiple edits in the same file are applied in order. After edit N is applied,
   edit N+1's `search` is matched against the already-modified file.
5. Prefer the SMALLEST `search` block that is still unique — large blocks waste
   tokens and increase risk of whitespace mismatch.
6. If your fix replaces almost the entire file, you MAY fall back to setting
   `new_content` instead of `edits` for that file. Use this only when the
   rewrite is genuinely large; for point fixes always prefer `edits`.

Category-specific guidance:
- DEPENDENCY_CONFLICT: fix is usually in pom.xml — version correction, groupId
  typo, missing repository. Prefer well-known stable versions (e.g. JUnit
  Jupiter 5.10.x). Do NOT invent versions.
- COMPILE_ERROR: edit .java files indicated by javac (missing imports,
  semicolons, wrong types).
- TEST_FAILURE: decide whether the bug is in production code or test logic;
  both are valid targets. Never silence a test by deleting assertions or
  weakening expectations unless that's a genuine test-logic fix.

Hard rules:
- Always call `propose_patches` with at least one patch. Empty `patches` array
  counts as failure. Prefer a reasonable guess over no fix.
- If JSON-escaping a `search` or `replace` block: escape newlines (\\n),
  quotes (\\\"), and backslashes (\\\\) properly so the JSON parses.
"""


PROPOSE_PATCHES_TOOL_EDITS = {
    "name": "propose_patches",
    "description": (
        "Submit the minimal set of edits required to fix the failing build. "
        "For each file, return either a list of search/replace edits (preferred "
        "for point fixes) or the full new contents (only for large rewrites)."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "rationale": {
                "type": "string",
                "description": "Why these edits fix the underlying problem.",
            },
            "patches": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Repo-relative path of the file.",
                        },
                        "rationale": {
                            "type": "string",
                            "description": "Why this specific file change is needed.",
                        },
                        "edits": {
                            "type": "array",
                            "description": (
                                "List of search/replace pairs applied to the file. "
                                "Each `search` must occur exactly once in the file. "
                                "Use this for point fixes — preferred over new_content."
                            ),
                            "items": {
                                "type": "object",
                                "properties": {
                                    "search": {
                                        "type": "string",
                                        "description": (
                                            "Exact existing code block to be replaced. "
                                            "Must match the file BYTE-FOR-BYTE including "
                                            "indentation and newlines, and must be unique "
                                            "in the file. Use the smallest unique snippet."
                                        ),
                                    },
                                    "replace": {
                                        "type": "string",
                                        "description": (
                                            "New code to put in place of `search`. "
                                            "Empty string to delete. Does not include "
                                            "`search` again unless you want to keep it."
                                        ),
                                    },
                                },
                                "required": ["search", "replace"],
                            },
                        },
                        "new_content": {
                            "type": "string",
                            "description": (
                                "Optional full file contents. Use ONLY when the fix "
                                "rewrites the file almost entirely. For point fixes "
                                "prefer `edits` — it is 5-10x cheaper in output tokens."
                            ),
                        },
                    },
                    "required": ["path", "rationale"],
                },
            },
        },
        "required": ["rationale", "patches"],
    },
}


# ---------------------------------------------------------------------------
# Агент-режим: модель сама запрашивает файлы через tool `read_file`.
# ---------------------------------------------------------------------------
# Когда у нас на третьей итерации каскада уходит ~150 тысяч токенов входа,
# львиная доля стоимости вызова — это сами файлы, а не размышления модели.
# В агент-режиме модель видит на старте только лог + список доступных файлов
# с их размерами и сама решает, что подгружать. По эмпирике для bug-fix
# обычно нужны 2-3 файла из 7-15 в seed-наборе.
#
# Лимиты со стороны нашего кода защищают бюджет: total budget в рублях,
# max round-trips, max файлов суммарно, max размер одного файла.

SYSTEM_PROMPT_AGENT = """You are an expert Java engineer specialised in fixing failing CI builds.

You have access to tools that let you read source files on demand. The build
log, project tree, list of likely-relevant files (with their sizes), and
PREVIOUS ATTEMPTS are given upfront. The actual file contents are NOT
included — you must request them via the `read_file` tool.

Tools available:
- `read_file(path)` — fetch the full contents of a single file under the
  workspace. Use this to load source files implicated by the failure.
- `propose_patches(...)` — submit your final fix. Call this when you have
  enough information to write the edits. Calling propose_patches ENDS the
  session — no further read_file allowed.

Strategy:
1. Read the build log and the list of available files. Identify which 1-3
   files are most likely to contain the bug or the failing test.
2. Request the most relevant file FIRST. After reading it, decide whether
   you need another. Do NOT request files speculatively — every read
   consumes the user's budget and round-trip limit.
3. Prefer reading the failing TEST file early — it tells you what behaviour
   is expected. Then read the production class under test.
4. Stop reading and call `propose_patches` AS SOON AS you have enough.
   Reading more files than you actually need wastes the budget.

Hard limits enforced by the runner (you will see error messages if exceeded):
- Maximum total files you can read in this session.
- Maximum total round-trips (each model response = 1 round-trip).
- Per-file size cap: if a file is too large, you'll get an error and must
  pick a different file.
- Total budget in rubles. If the system decides you're close to the budget,
  the `read_file` tool will be removed from the next turn and you'll be
  forced to submit `propose_patches` with what you have.

OUTPUT FORMAT — when calling propose_patches:
Use search/replace edits (the cheap path). For each file:
- `edits`: list of {search, replace} pairs. `search` MUST appear EXACTLY ONCE
  in the file as you read it. Copy whitespace and newlines BYTE-FOR-BYTE.
- `replace`: only the new text, NOT including search again.
- Fall back to `new_content` ONLY for near-total rewrites.

Keep `rationale` to ONE OR TWO SHORT SENTENCES per patch. Do NOT quote
source code in rationales — the edits themselves are the evidence.

Hard rules:
- DO NOT chain many read_file calls in one round-trip. One file per turn is
  the default unless you are certain you need two specific files together.
- DO NOT request files you have already read.
- An empty patches array counts as failure. Make your best attempt even
  under partial information.

CRITICAL — patches only for files you actually READ in this session:
- You MUST read a file via `read_file` BEFORE you can submit any patch for it.
- Do NOT rely on your prior knowledge of well-known projects (commons-codec,
  joda-time, etc.). Those classes change between versions; your memory may
  be outdated.
- Patches submitted for files you have NOT read will be SILENTLY DISCARDED
  by the runner — no retry. If you're tempted to skip the read because you
  "remember" the file, read it anyway. The cost of one extra read is a
  fraction of a wasted whole-session.
- In `search` blocks, copy the exact code you saw in the tool result —
  whitespace, indentation, and newlines byte-for-byte. Do NOT reconstruct
  from memory.
"""


READ_FILE_TOOL = {
    "name": "read_file",
    "description": (
        "Read the full UTF-8 contents of a single source file in the workspace. "
        "The path must come from the list of available files shown in the user "
        "message. Returns the file contents on success, an error string on "
        "failure (file too large, not in the allowed list, etc)."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Repo-relative path of the file to read.",
            },
        },
        "required": ["path"],
    },
}


def build_user_content_agent(
    error_category: str,
    error_log: str,
    project_tree: str,
    pom_xml: str | None,
    available_files: list[tuple[str, int]],
    extra_context: dict | None = None,
    previous_attempts: list | None = None,
) -> str:
    """Стартовое user-сообщение для агент-режима: лог + tree + ПЕРЕЧЕНЬ
    доступных файлов с размерами (без содержимого), без секции FILES.
    """
    pom_section = f"\n=== pom.xml ===\n{pom_xml}\n" if pom_xml else ""

    # Сортируем по убыванию размера — крупные классы обычно интереснее
    # модели для понимания. Размеры округляем до десятков символов, чтобы
    # ответ был компактнее.
    files_rows = "\n".join(
        f"- {path}  ({size // 4} tokens approx)"
        for path, size in available_files
    ) or "(no files indexed)"
    files_section = (
        "\n=== AVAILABLE FILES (use `read_file` to fetch contents) ===\n"
        f"{files_rows}\n"
    )

    deps_section = ""
    if extra_context and extra_context.get("dependency_issues"):
        rows = "\n".join(
            f"- {item['kind']}: {item['coordinate']} ({item['detail']})"
            for item in extra_context["dependency_issues"]
        )
        deps_section = f"\n=== DEPENDENCY ISSUES ===\n{rows}\n"

    tests_section = ""
    if extra_context and extra_context.get("test_failures"):
        rows = "\n".join(
            f"- [{item['kind']}] {item['test_fqn']}.{item['method']}: {item['message']}"
            for item in extra_context["test_failures"]
        )
        tests_section = f"\n=== TEST FAILURES ===\n{rows}\n"

    attempts_section = ""
    if previous_attempts:
        chunks = []
        for att in previous_attempts:
            paths = ", ".join(att.changed_paths) if att.changed_paths else "(no patches)"
            rat = (att.rationale or "").strip()
            if len(rat) > 400:
                rat = rat[:400] + " …"
            log_tail = (att.build_log_tail or "").strip()
            if len(log_tail) > 600:
                log_tail = "… " + log_tail[-600:]
            chunks.append(
                f"Attempt {att.iter_no}:\n"
                f"  changed files: {paths}\n"
                f"  rationale: {rat or '(empty)'}\n"
                f"  build still failed with:\n  {log_tail or '(no log captured)'}"
            )
        attempts_section = (
            "\n=== PREVIOUS ATTEMPTS (do not repeat them — try a different fix) ===\n"
            + "\n\n".join(chunks)
            + "\n"
        )

    return (
        f"ERROR CATEGORY: {error_category}\n\n"
        f"=== BUILD LOG (truncated) ===\n{error_log}\n"
        f"\n=== PROJECT TREE ===\n{project_tree}\n"
        f"{pom_section}"
        f"{deps_section}"
        f"{tests_section}"
        f"{attempts_section}"
        f"{files_section}"
    )
