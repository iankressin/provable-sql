---
name: Bug
about: verielt lets a wrong query through, blocks a correct one, or fails some other way
---

<!-- Title: the fix in one sentence, such as "Block a sum of values rounded row by row". The pull
request takes the ticket's title. -->

## What verielt gets wrong

<!-- One or two sentences. Say which it is:
- a miss: verielt lets through a query that gives a wrong answer;
- a false alarm: verielt blocks a query that is correct;
- another fault, such as a crash or a wrong message. -->

## The query

<!-- The smallest query that shows it, and the contract it runs against: a suite under
evals/suites/, an example under examples/, or a contract pasted below the query. For a fault that
needs no query, give the command and its files. -->

```sql

```

## What verielt reports, and what it should report

<!-- The command you ran and what it printed. Then what you expected: the rule that should fire, the
check that should break, or a clean pass. -->

## Why it matters

<!-- The wrong number someone would publish, or the correct work verielt stops. If you have input
rows on which the query gives a wrong result, add them, with the right result. -->

## Source

<!-- A paper, a post or an incident, if the finding comes from one. -->

## Out of scope

<!-- What this ticket leaves alone. -->
