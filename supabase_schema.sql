-- Run once in Supabase Dashboard > SQL Editor.
create extension if not exists pgcrypto;

create table if not exists public.lrc_files (
    id uuid primary key default gen_random_uuid(),
    user_id uuid not null references auth.users(id) on delete cascade,
    filename text not null check (char_length(filename) between 1 and 255),
    lrc_content text not null default '',
    status text not null default 'original' check (status in ('original', 'modified')),
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now()
);

create table if not exists public.transcription_usage (
    id uuid primary key default gen_random_uuid(),
    user_id uuid not null references auth.users(id) on delete cascade,
    request_key text not null,
    audio_seconds integer not null check (audio_seconds > 0),
    created_at timestamptz not null default now()
);
alter table public.transcription_usage add column if not exists request_key text not null default 'legacy';
alter table public.transcription_usage alter column request_key drop default;
-- SHA-256 of a nonce held only by the web server; lets it refund a failed attempt.
alter table public.transcription_usage add column if not exists release_hash text;

-- One file per song: the status says how far it is, and original_content keeps
-- the transcription as it was before the first save. 'original' and 'modified'
-- are the statuses of files saved before this change.
alter table public.lrc_files add column if not exists original_content text;
alter table public.lrc_files drop constraint if exists lrc_files_status_check;
alter table public.lrc_files add constraint lrc_files_status_check
    check (status in ('original', 'modified', 'draft', 'corrected', 'synced'));

alter table public.lrc_files enable row level security;
alter table public.transcription_usage enable row level security;
grant select, insert, update, delete on public.lrc_files to authenticated;

drop policy if exists "owners read lrc" on public.lrc_files;
drop policy if exists "owners create lrc" on public.lrc_files;
drop policy if exists "owners update lrc" on public.lrc_files;
drop policy if exists "owners delete lrc" on public.lrc_files;
create policy "owners read lrc" on public.lrc_files for select to authenticated
    using ((select auth.uid()) = user_id and
           (coalesce(((select auth.jwt())->>'is_anonymous')::boolean, false) is false
            or created_at >= now() - interval '7 days'));
create policy "owners create lrc" on public.lrc_files for insert
    to authenticated with check ((select auth.uid()) = user_id);
create policy "owners update lrc" on public.lrc_files for update
    to authenticated using ((select auth.uid()) = user_id and
           (coalesce(((select auth.jwt())->>'is_anonymous')::boolean, false) is false
            or created_at >= now() - interval '7 days'))
    with check ((select auth.uid()) = user_id);
create policy "owners delete lrc" on public.lrc_files for delete
    to authenticated using ((select auth.uid()) = user_id and
           (coalesce(((select auth.jwt())->>'is_anonymous')::boolean, false) is false
            or created_at >= now() - interval '7 days'));

create schema if not exists private;
revoke all on schema private from public, anon;
grant usage on schema private to authenticated;

drop function if exists public.reserve_transcription(integer);
drop function if exists public.reserve_transcription(integer, text);
drop function if exists public.reserve_transcription(integer, text, text);
drop function if exists private.reserve_transcription(integer, text);
create or replace function private.reserve_transcription(
    p_audio_seconds integer, p_request_key text, p_release_hash text default null)
returns jsonb language plpgsql security definer set search_path = pg_catalog, public as $$
declare
    usage_id uuid;
    uid uuid := auth.uid();
    anonymous boolean := coalesce((auth.jwt()->>'is_anonymous')::boolean, false);
    request_limit integer := case when anonymous then 3 else 10 end;
    duration_limit integer := case when anonymous then 600 else 900 end;
    used integer;
    ip_used integer;
begin
    if uid is null then raise exception 'Authentication required'; end if;
    if p_audio_seconds < 1 or p_audio_seconds > duration_limit then
        raise exception 'Audio exceeds the % minute limit for this account', duration_limit / 60;
    end if;
    perform pg_advisory_xact_lock(hashtext(uid::text));
    select count(*) into used from public.transcription_usage
      where user_id = uid and created_at >= date_trunc('day', now());
    if used >= request_limit then
        raise exception 'Daily transcription limit reached (% per day)', request_limit;
    end if;
    if anonymous then
        select count(*) into ip_used from public.transcription_usage
          where transcription_usage.request_key = p_request_key
            and created_at >= date_trunc('day', now());
        if ip_used >= 6 then raise exception 'Guest limit reached for this network'; end if;
    end if;
    insert into public.transcription_usage(user_id, request_key, audio_seconds, release_hash)
      values(uid, p_request_key, p_audio_seconds, p_release_hash)
      returning id into usage_id;
    return jsonb_build_object('used', used + 1, 'limit', request_limit,
                              'remaining', request_limit - used - 1,
                              'usage_id', usage_id);
end $$;

revoke all on function private.reserve_transcription(integer, text, text) from public, anon;
grant execute on function private.reserve_transcription(integer, text, text) to authenticated;

create function public.reserve_transcription(
    p_audio_seconds integer, p_request_key text, p_release_hash text default null)
returns jsonb language sql security invoker set search_path = pg_catalog, private as $$
    select private.reserve_transcription(p_audio_seconds, p_request_key, p_release_hash)
$$;
revoke all on function public.reserve_transcription(integer, text, text) from public;
revoke all on function public.reserve_transcription(integer, text, text) from anon;
grant execute on function public.reserve_transcription(integer, text, text) to authenticated;

-- Refund a reservation whose transcription failed. The caller must present the
-- nonce whose hash was stored at reservation time. Only the web server knows
-- it, so a user cannot refund a transcription that succeeded.
create or replace function private.release_transcription(p_usage_id uuid, p_release_nonce text)
returns boolean language plpgsql security definer set search_path = pg_catalog, public as $$
declare
    removed integer;
begin
    if auth.uid() is null then raise exception 'Authentication required'; end if;
    delete from public.transcription_usage
      where id = p_usage_id
        and user_id = auth.uid()
        and release_hash is not null
        and release_hash = encode(sha256(convert_to(p_release_nonce, 'UTF8')), 'hex')
        and created_at >= now() - interval '1 hour';
    get diagnostics removed = row_count;
    return removed > 0;
end $$;

revoke all on function private.release_transcription(uuid, text) from public, anon;
grant execute on function private.release_transcription(uuid, text) to authenticated;

create or replace function public.release_transcription(p_usage_id uuid, p_release_nonce text)
returns boolean language sql security invoker set search_path = pg_catalog, private as $$
    select private.release_transcription(p_usage_id, p_release_nonce)
$$;
revoke all on function public.release_transcription(uuid, text) from public;
revoke all on function public.release_transcription(uuid, text) from anon;
grant execute on function public.release_transcription(uuid, text) to authenticated;

create or replace function private.get_usage_status()
returns jsonb language plpgsql security definer set search_path = pg_catalog, public as $$
declare
    uid uuid := auth.uid();
    anonymous boolean := coalesce((auth.jwt()->>'is_anonymous')::boolean, false);
    request_limit integer := case when anonymous then 3 else 10 end;
    duration_limit integer := case when anonymous then 600 else 900 end;
    used integer;
    own_audio_seconds bigint;
    shared_hour_seconds bigint;
    shared_day_seconds bigint;
    saved_files integer;
    next_expiry timestamptz;
begin
    if uid is null then raise exception 'Authentication required'; end if;
    select count(*), coalesce(sum(audio_seconds), 0) into used, own_audio_seconds
      from public.transcription_usage
      where user_id = uid and created_at >= date_trunc('day', now());
    select coalesce(sum(audio_seconds), 0) into shared_hour_seconds
      from public.transcription_usage where created_at >= now() - interval '1 hour';
    select coalesce(sum(audio_seconds), 0) into shared_day_seconds
      from public.transcription_usage where created_at >= date_trunc('day', now());
    select count(*), min(created_at + interval '7 days') into saved_files, next_expiry
      from public.lrc_files where user_id = uid
        and (anonymous is false or created_at >= now() - interval '7 days');
    return jsonb_build_object(
        'used', used,
        'limit', request_limit,
        'remaining', greatest(request_limit - used, 0),
        'audio_seconds_today', own_audio_seconds,
        'max_audio_seconds', duration_limit,
        'reset_at', date_trunc('day', now()) + interval '1 day',
        'retention_days', case when anonymous then 7 else null end,
        'saved_files', saved_files,
        'next_expiry_at', case when anonymous then next_expiry else null end,
        'shared_hour_seconds', shared_hour_seconds,
        'shared_day_seconds', shared_day_seconds
    );
end $$;

revoke all on function private.get_usage_status() from public, anon;
grant execute on function private.get_usage_status() to authenticated;

create or replace function public.get_usage_status()
returns jsonb language sql security invoker set search_path = pg_catalog, private as $$
    select private.get_usage_status()
$$;
revoke all on function public.get_usage_status() from public;
revoke all on function public.get_usage_status() from anon;
grant execute on function public.get_usage_status() to authenticated;

create or replace function public.touch_updated_at() returns trigger
language plpgsql set search_path = public as $$
begin new.updated_at = now(); return new; end $$;
drop trigger if exists lrc_files_touch_updated_at on public.lrc_files;
create trigger lrc_files_touch_updated_at before update on public.lrc_files
for each row execute function public.touch_updated_at();

create index if not exists lrc_files_user_created_idx
    on public.lrc_files(user_id, created_at desc);
create index if not exists transcription_usage_user_created_idx
    on public.transcription_usage(user_id, created_at desc);
create index if not exists transcription_usage_request_created_idx
    on public.transcription_usage(request_key, created_at desc);

drop policy if exists "usage hidden from clients" on public.transcription_usage;

-- Daily cleanup at 03:15 UTC. Removes guest files past the 7-day retention
-- (already hidden from their owners by the policies above) and usage rows
-- older than 30 days, which no limit looks at any more.
create extension if not exists pg_cron;

create or replace function private.cleanup_expired_data()
returns void language sql security definer set search_path = pg_catalog, public as $$
    delete from public.lrc_files f using auth.users u
      where f.user_id = u.id and u.is_anonymous
        and f.created_at < now() - interval '7 days';
    delete from public.transcription_usage
      where created_at < now() - interval '30 days';
$$;
revoke all on function private.cleanup_expired_data() from public, anon, authenticated;

select cron.schedule('soniscript-cleanup', '15 3 * * *',
                     'select private.cleanup_expired_data()');
