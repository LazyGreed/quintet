# Quickstart

1. [Install Quintet](install.md) and restart Pi.
2. Open a project and ask for a small change with an observable acceptance condition.
3. Denia delegates the implementation to Felix and checks the actual diff and test results. Consequential changes require independent review from Vera.
4. For parallel work, use isolated worktrees and V2 dependency gates. Keep one writer per path.
5. Read the result, exact checks, gaps and decisions before approving any required merge or publication.

Example: "Fix the failing parser test without changing the public interface. Verify the regression and the relevant suite."

[Full V2 procedure](../workflows/v2.md) · [Verification reference](workflow.md)
