# Conventions

These are the project owner's rules for new code. Follow them when you add a
feature. Do not refactor old code just to match them unless the owner asks.

## Modules are small and separate

- Build a feature as several modules, not one big file.
- Each module has one job and a clear interface: a small set of public
  functions, classes and types. Keep the rest private.
- A component must be workable on its own. I must be able to review, test or
  replace it without loading the whole feature.
- Keep the dependency direction one way. A layer calls the layer below it, not
  the other way round.

## Folders are logical

- Put modules in the folder that matches what they do. Make a new sub-folder
  when a group of modules has its own clear purpose.
- Do not keep everything in one folder. A guideline: a folder should hold about
  10 to 12 files at most. This is not a hard rule. Follow it when the split
  makes sense, and leave a file where it is when it does not.
- If a module fits no folder, leave it at the current level. Do not invent a
  vague folder such as `utils/` or `misc/`.
- Shared code that both sides use (`config`, `log`) belongs above the layers,
  not inside one of them.

## Before you change something

- Read the folder and the README first. Match the existing style and layout.
- Edit an existing module before you add a new one.
- When you move a module, update its imports, its docs and its entry points in
  the same change. Run a compile or import check after a move.

## Configuration driven development

- Any new feature development, expose a lever for control in the server.json
  configuration where applicable. Good levers allow the user to tune the
  application to how they need it: frequency, optional features and adjustable
  levels should be tunable. Don't over-do it either.

## Secrets

- Do not read or access files in any `secrets` folder in any way. Credential
  files are for server-side tools only. The model calls the tool; the tool
  reads the credential.
