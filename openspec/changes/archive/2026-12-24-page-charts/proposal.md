# Proposal

## Why

The page gives one number of workers and a table of days. It does not show when
workers ran, how near to the limit they were, or how two days compare.

## What Changes

- The report has the largest number of workers in each of the last 96 quarters of an hour.
- The page draws that, the workers per day and the estimated cost per day as charts.
- The table of days stays, closed until the reader opens it.

## Impact

- The ledger already holds the start and end of each worker, so nothing new is collected.
- The content security policy of the page does not change: the charts are markup and inline style.
- The dashed line is the current limit. The page does not draw earlier limits.
