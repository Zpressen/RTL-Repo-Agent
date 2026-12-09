"""Read selected declarations from frozen module planning inputs."""

import re


def macro_definitions(text, symbols):
    """Keep the original define, its continuation lines and enclosing branches."""
    wanted = set(symbols)
    definitions, conditions = [], []
    lines = iter(text.splitlines())
    for line in lines:
        directive = re.match(r'\s*`(ifdef|ifndef|elsif|else|endif|define)\b\s*(\w+)?', line)
        if not directive:
            continue
        operation, name = directive.groups()
        if operation == 'define':
            body = [line]
            while body[-1].rstrip().endswith('\\'):
                continuation = next(lines, None)
                if continuation is None:
                    break
                body.append(continuation)
            if name in wanted:
                definitions.append({'definition': '\n'.join(body), 'conditions': [list(branches) for branches in conditions]})
        elif operation in ('ifdef', 'ifndef'):
            conditions.append([line.strip()])
        elif operation in ('elsif', 'else') and conditions:
            conditions[-1].append(line.strip())
        elif operation == 'endif' and conditions:
            conditions.pop()
    return definitions
