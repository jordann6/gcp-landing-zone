# ADR-0014: Gemini summary in the incident email, as advice only

- **Status:** accepted
- **Date:** 2026-12-30

## Context

The incident email lists the alerts, the likely first service and up to three
recent changes. The reader still has to work out which change matters. In the
first live session the top suspects for a sample database alert were a node
being added and an account being enabled, neither of which would take a database
down. The list was right and unhelpful.

## Decision

`incident-triage` asks Gemini on Vertex AI for a short summary after grouping and
the change lookup are finished and saved. The email gets one extra line: a likely
cause, a confidence, the changes it rests on, and one thing to check first.

**Advice only.** Nothing reads the answer but a person. It cannot change the
grouping, the suspects, the severity or whether an email is sent, and the handler
never sees it. Actions still come from the fixed table and levels in ADR-0012.

**The email does not depend on it.** One try, 12 seconds in total. A failure, a slow
answer or a malformed one becomes "none this time", and the facts are unchanged.
The summary must be done 40 seconds into the request, counted from its start, or
the model is not asked. Saving it gets 5 seconds more, and a failed save is logged
and ignored.

**Checkable.** The model sees only the changes the email lists, so it cannot cite
one the reader does not have. It is told when the search for changes failed or was
partial.

**Untrusted in, untrusted out.** Whoever makes a change picks its resource name,
so the prompt can carry someone else's instructions. The prompt says to treat it
as data, but the design does not rely on that. The answer must be the JSON asked
for, may cite only changes in the list, and is shown at low confidence if it cites
none. It is never shown at high confidence unless a cited change worked, came before the
first alert, and was within 15 minutes of an alert. In the first live test the model was "high" about a
failover that had finished cleanly 31 minutes before. Links, addresses, dotted names and host:port pairs are removed, and an answer that mentions
approving anything is dropped, because the approval command is what an attacker
would want the reader to run. A misleading sentence can still get through. The
email labels the line as AI and shows the facts next to it.

**Permission.** A custom role with `aiplatform.endpoints.predict` only, for
`sa-incident-triage`. That identity reads one audit log view and writes incident
records, and holds nothing on any workload project.

**Data.** The prompt goes to the US multi-region endpoint. It holds alert and
change details from this environment. It does not hold email addresses, only
whether a person or a service account made the change.

**Model.** `gemini-3.8-flash`, a stable ID that Google keeps until at least
September 2, 2027. The model is a variable.

## Alternatives rejected

| Option | Why not |
| ------ | ------- |
| Let the model choose or rank the fix | Its input can be written by an attacker. An action must not follow from it |
| Call it from the handler | That identity can change IAM and fail over the database |
| Send the summary as a second email | Easy to miss, and it would arrive apart from the facts it should be checked against |
| Give the model tools to query logs itself | More permissions and more time, for an email that has to go out now |

## Consequences

- Off by default (`enable_summary` in `incident/`). When off, the email line says "off".
- Each email costs a fraction of a cent. Incidents that only gain a minor alert ask nothing.
- A retry repeats the saved summary while the facts are the same, so Google still
  drops a repeated email. If they changed, or the save failed, it asks again.
- The summary can be wrong. Nothing here measures how often. Compare it with what
  happened before trusting it more.
- This is a language model explaining rule-based results. It does not detect
  anything, and no baseline is learned.
