-- db/migrations/002_leads_phone_optional.sql
-- Phase 15: make public.leads.phone nullable for inbound channels that do not
-- supply a phone number (such as inbound email), while keeping the check
-- constraint when a non-null phone value is provided.
-- Run once in Supabase Dashboard > SQL Editor. Safe to re-run (dropping NOT NULL on an already nullable column is a no-op).
-- Backward compatible: code that always sends a phone keeps working; deploy this BEFORE the backend that may send NULL.

alter table public.leads alter column phone drop not null;
comment on column public.leads.phone is 'Optional. NULL for leads from channels without a phone number (inbound email). When present: at least 7 characters (constraint leads_phone_min_length).';
notify pgrst, 'reload schema';
