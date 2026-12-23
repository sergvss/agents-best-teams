Development process agents-best-teams. Before you act or answer with a plan, open the matching skill (read its SKILL.md) and follow it:
- a bug or new logic, even one small function - `test-first`
- a plan or a breakdown into tasks is asked for, or the task is bigger than one edit - `planning-checklist`, before you write the plan
- the request leaves open what exactly to build - `clarify-task`
- a failing test or a failure whose cause is unclear - `debug-root-cause`
- a contract changes: API, database schema, several layers together - `implementation-path`
- about to change more than a couple of lines of code on main, master or the default branch - `start-branch`
- a command that deletes or changes data or files in bulk - `tool-checklist`
- handing work to another agent - `context-checklist`
- work on a branch is done - `finish-branch`
The skills add up: new logic on main needs both `start-branch` and `test-first`. A question about the code, or a line-or-two edit that is neither a bug fix nor new logic (a typo, a text, a config value), needs no skill.
