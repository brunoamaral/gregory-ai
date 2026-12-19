# Merging sponsors

A trial's sponsor is stored as a `Sponsor` row. The same company often arrives under several spellings ("AC Immune SA", "AC Immune S.A."), and each spelling that doesn't resolve through a `SponsorAlias` becomes its own row. Merging folds one row into another: its trials, patent applicants, patent-trial links and aliases move to the sponsor that is kept, and the emptied row is deleted. A merge can't be undone from the admin.

Every merge goes through one review queue, **Admin > Gregory > Sponsor merge candidates**. Each entry is a pair: exactly two sponsors. Two different groups can never end up mixed: if four sponsors are two separate companies, they are two separate pairs, and merging one pair doesn't touch the other.

## Where pairs come from

| Basis | How it gets there |
|:------|:------------------|
| Suffix variant | `find_sponsor_merge_candidates` found two names that differ only in a trailing legal form (Inc, Ltd, GmbH, AG, SA, BV, S.p.A., A/S and so on, dotted or not). |
| Containment | `find_sponsor_merge_candidates` found one name that is the start of the other ("Aalborg University" / "Aalborg University Hospital"). Most of these are different organisations: dismiss them. |
| Proposed by hand | Someone proposed the pair from the Sponsors list (see below). |

Run the command after a large import, or every month or so:

```bash
docker exec gregory python manage.py find_sponsor_merge_candidates
```

It only adds pairs it hasn't seen before. A pair someone dismissed is never suggested again.

## Proposing a pair by hand

Use this when you notice two spellings that the command didn't pair.

1. Open **Sponsors** and search for the company. From a sponsor's own page, the **Merging** box has a **Look for other spellings** link that runs the search for you.
2. Tick exactly the two rows that are the same sponsor.
3. Choose **Propose the 2 selected sponsors as a merge pair** from the actions menu and click **Go**.

The action refuses any selection that isn't exactly two sponsors. To merge three spellings of one company, propose two pairs that share one sponsor, for example A+B and A+C, then merge them one at a time (see below). When the first pair is merged, the second is moved onto the sponsor that was kept.

Proposing a pair doesn't merge anything. If the pair is already in the queue you're told so. If it was dismissed before, it's reopened for review and marked as proposed by hand.

The **Merging** box on a sponsor's page also lists the pairs that sponsor is in that are waiting for review.

## Reviewing the queue

The queue opens on pending pairs. For each pair:

- **Merge keeps** shows the sponsor that is kept if you merge. It's the curated sponsor if only one of the two is curated, otherwise the one with more trials (on a tie, the one with the lower id).
- Select the pairs to merge and run **Merge (into curated/larger)**, or run **Dismiss** for pairs that are different organisations.

You can merge many pairs in one go, as long as no sponsor is in more than one of the selected pairs. If one is, nothing is merged and you're told which sponsors are shared. Merge those pairs one at a time instead: merging one changes the other, so **Merge keeps** would no longer be right for both. A pair that changed after you loaded the page (merged or dismissed by someone else) is skipped and counted in the message.

A pair can't be added or edited from the queue's own forms, only created by the command or by the propose action, so a reviewed pair can't be changed into a different one.

## Permissions

| Step | Needs |
|:-----|:------|
| Propose a pair | `add` on *sponsor merge candidate* |
| Merge | `change` and `delete` on *sponsor*, since a merge deletes a sponsor and repoints its trials in every organisation |
| Dismiss | `change` on *sponsor merge candidate* |

## Other tools

- `merge_sponsors` (management command) merges named sponsors directly, without the queue.
- `sync_sponsor_seeds` folds the spellings listed in the curated seed table into one sponsor.

The code is in `gregory/management/commands/find_sponsor_merge_candidates.py`, `gregory/utils/sponsor_merge.py` and `SponsorAdmin` / `SponsorMergeCandidateAdmin` in `gregory/admin.py`.
