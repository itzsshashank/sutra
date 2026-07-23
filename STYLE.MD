# Coding Style

## Core Philosophy

Code should solve the problem with the minimum complexity necessary.

## General

- Prefer fewer lines.
- Prefer readability over abstraction.
- Do not introduce helpers used only once.
- Do not wrap standard library functions without reason.
- Avoid defensive programming unless there is a realistic failure mode.
- Avoid deep nesting.
- Prefer early returns.
- Use context managers.
- Remove dead code.
- Do not optimize for hypothetical future requirements.

## Comments

Comment *why*, not only *what*.


BAD:
```python
# Copy the database
shutil.copy2(db_path, temp_db)
```

This adds no value—the code already says it's copying the database.

GOOD:
```python
# Copy the database because Chrome keeps the original locked while running.
shutil.copy2(db_path, temp_db)
```

## Functions

- Keep functions cohesive.
- Avoid splitting functions just for the sake of small size.
- Don't create classes when a dict or tuple is enough.

## Dependencies

- Prefer the standard library.
- Add a dependency only if it substantially improves the solution.

## Output

Write code as if another senior engineer will maintain it.


