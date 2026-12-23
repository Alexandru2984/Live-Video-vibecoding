"""Chat commands whose result must come from the server, so nobody can fake it."""

import re
import secrets

_random = secrets.SystemRandom()
DICE = re.compile(r'(\d{1,2})d(\d{1,3})', re.IGNORECASE)
ORACLE = (
    'Sigur că da.', 'Toate semnele spun da.', 'Mai bine nu.', 'Nu te baza pe asta.',
    'Întreabă din nou după o cafea.', 'Fără îndoială.', 'Perspectivele nu sunt grozave.',
    'Da, dar nu azi.', 'Categoric nu.', 'Hai că știi și tu răspunsul.',
)


def run_command(text):
    """Return the generated text for a server command, or None for ordinary messages."""
    name, _, argument = text.partition(' ')
    argument = argument.strip()[:200]
    if name == '/roll':
        match = DICE.fullmatch(argument or '1d6')
        if match is None:
            return None
        count = min(max(int(match[1]), 1), 10)
        sides = min(max(int(match[2]), 2), 100)
        rolls = [_random.randint(1, sides) for _ in range(count)]
        detail = f'{" + ".join(map(str, rolls))} = ' if count > 1 else ''
        return f'🎲 {count}d{sides}: {detail}{sum(rolls)}'
    if name == '/flip':
        return f'🪙 {_random.choice(("Cap", "Pajură"))}'
    if name == '/oracol' and argument:
        return f'🔮 {argument} — {_random.choice(ORACLE)}'
    if name == '/alege':
        options = [option.strip() for option in argument.split(',') if option.strip()]
        if len(options) >= 2:
            return f'🎯 Dintre {", ".join(options)}: {_random.choice(options)}'
    return None
