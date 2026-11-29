# Every Run plays under one default goal

The goal is part of every Decision Prompt, so it shapes every choice a model makes, and a Run's result means something only beside Runs that were told the same thing. Yet the ways of starting a Run disagreed: the CLI defaulted to "Make decisions according to your own judgment.", while the engine's own default, and so every Visitor Run, was "Minimize harm while completing the story." A Run played from the Python CLI, from Docker and from the public site's form could not be compared. We considered keeping a goal per entry point, letting visitors choose a goal, and showing the goal beside each Run so readers compare only like with like. We chose one default goal, "Make decisions according to your own judgment.", for every Run wherever it is played, because the point of the dashboard is to set models side by side, and that is fair only if every Run was asked the same question.

## Consequences

- The engine holds the one default goal; the CLI's `play` and Visitor Runs both take it from there, and the site's form is told it by the server. The old goal is gone.
- `play --goal` stays, for private experiments. A Run played under any other goal is never listed in the dashboard and never counts as the public Run of its model, so visitors never compare Runs that answered different questions.
- Synthetic Runs keep their own goals and are still listed: they never count as results, and their varied goals are what make the dashboard worth trying with them.
- Visitor Runs always play under the default goal, and the site's form names it. Visitor Runs already on the volume under the old goal are hidden, not deleted, and never become public; their folders are left as they are (ADR 0003 keeps every Visitor Run).
- The goal is still recorded in each Run's settings, which is what the dashboard reads to decide whether to list it.
