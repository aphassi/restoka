-- Run as database owner only in the intended Restoka database.
-- psql -v scheduler_role=restoka_neon_01_scheduler -f database/grant_salon_sync.sql
BEGIN;
GRANT INSERT, UPDATE ON appointments, suppliers TO :"scheduler_role";
GRANT INSERT, UPDATE, DELETE ON inventory, consumption_rules TO :"scheduler_role";
GRANT USAGE ON SEQUENCE consumption_rules_id_seq TO :"scheduler_role";
COMMIT;
