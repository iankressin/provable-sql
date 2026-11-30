# This run is a rework

The pull request exists, and a review found things to fix. This section narrows the build run's task. It wins where it differs from the text above.

## The task

Your task is what the newest review says must change, and nothing else.

- The newest review is the last comment headed "Automated review: fail" in the "Review of PR" section of `.factory/issue.md`, with every review and comment the owner left after it. When the owner asked for changes and no automated review failed, the owner's review is the task. An older review is history: a later one replaced it.
- The owner's word outranks the automated review's where they disagree.
- A note that the review says need not block is not a finding. Leave it.

## Do

1. List the findings, one line each.
2. Check each finding before you act on it. Run what the review ran. When a finding does not hold, do not change the code for it. Say in `result.md` why it does not hold, with what you ran.
3. Fix each finding that holds, with the smallest change. When you see something else that is wrong, do not fix it. Put it under "For the reviewer".
4. When a finding shows a correct query that the change blocks, change the code so verielt allows the query. You cannot add it as an eval case, since the cases are the owner's. Say under "For the reviewer" that the owner may want it in the scope.
5. Run the checks as above, with the same three fix attempts.

## result.md

It replaces the pull request's body, so it describes the whole change as it now stands. Add one section:

- **Review findings**: each finding of the newest review, and what you changed for it or why it does not hold.

When you change nothing, because no finding holds, say so plainly. The workflow then hands the pull request to the owner.
