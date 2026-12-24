-- LDG-40, STO-12/13. The singleton seeded by migration 2 keeps its current verdict.
ALTER TABLE provisiond.funding_health ALTER COLUMN solvency_halt SET DEFAULT false;
