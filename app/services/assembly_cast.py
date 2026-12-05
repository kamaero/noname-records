"""Старые подписи дикторов в дублях сверяются с действующим назначением."""
from app.models import AudioFile, BookBudget, Character, TelegramAuthAccount, User
from app.services.chapter_titles import TITLE_ROLE
from app.services.role_deadlines import same_person
from app.services.role_identity import CHARACTER_PREFIX
from app.services.telegram import _normalize_person_name
from app.v2.cast_ops import approved_actor, cast_canonicalizer, parse_actor_name


def _actor_matcher(db):
    """Короткое имя учитывается лишь при единственном адресате во всей студии.

    Нечёткое совпадение нетранзитивно: одно слово подходит двум разным людям и не
    может склеить их в одну личность. Учётки объединяет только явный user_id,
    а перестановку слов имени допускаем внутри одной записи имени.
    """
    def signature(raw):
        name, _tentative = parse_actor_name(str(raw or ""))
        return tuple(sorted(_normalize_person_name(name).split()))

    registered: dict[tuple[str, ...], set[tuple[str, str]]] = {}
    users = db.query(User.id, User.display_name).all()
    user_ids = {str(uid) for uid, _name in users}
    accounts = [(("user", str(uid)), name) for uid, name in users]
    accounts.extend((("user", str(uid)) if str(uid) in user_ids else ("telegram", str(tid)), name)
                    for tid, uid, name in db.query(TelegramAuthAccount.id, TelegramAuthAccount.user_id,
                                                  TelegramAuthAccount.display_name).all())
    for identity, name in accounts:
        key = signature(name)
        if key:
            registered.setdefault(key, set()).add(identity)
    names = set(registered)
    for column in (Character.actor_name, BookBudget.narrator_actor_name, AudioFile.actor_name):
        for (raw,) in db.query(column).distinct().all():
            key = signature(raw)
            if key:
                names.add(key)
    # Сокращённое имя — возможный псевдоним полного, а не ещё один человек.
    # При нескольких полных именах оно останется неоднозначным при разрешении.
    token_sets = {key: set(key) for key in names}
    full_names = [key for key, tokens in token_sets.items()
                  if not any(tokens < other for other in token_sets.values())]
    resolved = {}

    def resolve(raw):
        key = signature(raw)
        if key not in resolved:
            identities = set(registered.get(key, set()))
            if not identities or len(key) == 1:
                candidates = [key] if key in full_names else [
                    name for name in full_names if same_person(" ".join(key), " ".join(name))
                ]
                for candidate in candidates:
                    identities.update(registered.get(candidate, {("name", " ".join(candidate))}))
            resolved[key] = next(iter(identities)) if len(identities) == 1 else None
        return resolved[key]

    def matches(recorded, assigned):
        identity = resolve(assigned)
        return identity is not None and identity == resolve(recorded)

    return matches


def cast_takes(db, identities, files):
    canonical = cast_canonicalizer(identities.characters)
    cast = {row.name: row for row in identities.characters}
    matches = None
    result = []
    for item in files:
        role = str(item.role or "").strip()
        ref = getattr(item, "role_ref", "") or ""
        if identities.typed:
            character = identities.by_id.get(ref[len(CHARACTER_PREFIX):]) if ref.startswith(CHARACTER_PREFIX) else None
        else:
            character = None if identities.is_narrator(role) or role == TITLE_ROLE else cast.get(canonical(role))
        actor = approved_actor(character.actor_name) if character is not None else ""
        if actor:
            if matches is None:
                matches = _actor_matcher(db)
            if not matches(item.actor_name, actor):
                continue
        result.append(item)
    return result
