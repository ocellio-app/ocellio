-- migrations/0022_pulse_seen.sql
-- S5-A Puls: "Zuletzt hier"-Marker. prev = Marker-Position (Ende des vorherigen
-- Besuchs), last = rollierendes Ende des aktuellen Besuchs. Ein "Besuch" endet,
-- wenn > 30 min (App-Logik) kein Puls-Load kam.
ALTER TABLE users
  ADD COLUMN pulse_seen_prev timestamptz,
  ADD COLUMN pulse_seen_last timestamptz;
