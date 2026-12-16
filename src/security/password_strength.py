from dataclasses import dataclass

try:
    from zxcvbn import zxcvbn as _zxcvbn
except ImportError:
    _zxcvbn = None


@dataclass
class StrengthResult:
    score: int  # 0-4
    label: str
    feedback: str
    acceptable: bool


_LABELS = {
    0: "очень слабый",
    1: "слабый",
    2: "средний",
    3: "хороший",
    4: "отличный",
}


def check_password_strength(password: str) -> StrengthResult:
    if not password:
        return StrengthResult(
            score=0,
            label=_LABELS[0],
            feedback="Пароль не может быть пустым",
            acceptable=False,
        )
    if _zxcvbn is None:
        acceptable = len(password) >= 14
        return StrengthResult(
            score=3 if acceptable else 1,
            label="хороший" if acceptable else "слабый",
            feedback="Установите zxcvbn для точной оценки",
            acceptable=acceptable,
        )

    # zxcvbn отвергает пароли длиннее 72 символов — оцениваем префикс,
    # приемлемость длинного пароля при этом не занижаем.
    try:
        result = _zxcvbn(password[:72])
    except Exception:
        return StrengthResult(
            score=1,
            label=_LABELS[1],
            feedback="Не удалось оценить надёжность пароля",
            acceptable=False,
        )
    score = result["score"]
    hints = result.get("feedback", {}).get("warning") or ""
    suggestions = result.get("feedback", {}).get("suggestions") or []
    extra = "; ".join(suggestions[:2])
    feedback = hints or extra or "Используйте длинную уникальную фразу"
    return StrengthResult(
        score=score,
        label=_LABELS.get(score, "неизвестно"),
        feedback=feedback,
        acceptable=(score >= 2 and len(password) >= 8) or score >= 3,
    )


def format_strength(password: str) -> str:
    s = check_password_strength(password)
    bars = "█" * (s.score + 1) + "░" * (4 - s.score)
    status = "✅" if s.acceptable else "⚠️"
    return f"{status} Надёжность: {s.label} [{bars}]\n💡 {s.feedback}"
