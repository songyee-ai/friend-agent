-- 크레딧 원장. 0001_init.sql 다음에 SQL Editor에 붙여 넣어 실행한다.
--
-- 잔액 칸 하나를 고치지 않고, 크레딧이 늘고 준 기록을 한 줄씩 쌓기만 한다. 잔액은 그 사용자의 delta 합계다.
-- ref 를 유일하게 두어 같은 일(가입 무료, 같은 메시지, 같은 결제)이 두 번 기록되지 않게 데이터베이스가 막는다.
-- 잘못 차감했다면 줄을 지우지 않고 되돌리는 줄을 새로 쌓는다.
--
-- 0001과 같이 RLS를 켜고 정책은 만들지 않는다. 함수도 서버(service_role, secret key)만 부를 수 있게 한다.

create table if not exists public.credit_ledger (
  id bigint generated always as identity primary key,
  user_id uuid not null references auth.users (id) on delete cascade,
  delta integer not null check (delta <> 0),   -- 늘면 +, 줄면 -
  reason text not null,                        -- signup, message, refund, purchase
  ref text not null unique,                    -- signup:사용자ID, message:무작위, refund:message:무작위, order:주문번호
  created_at timestamptz not null default now()
);
create index if not exists credit_ledger_user_idx on public.credit_ledger (user_id, id);

alter table public.credit_ledger enable row level security;

-- 잔액 = 원장 합계
create or replace function public.credit_balance(p_user uuid)
returns integer
language sql
stable
set search_path = ''
as $$
  select coalesce(sum(delta), 0)::integer from public.credit_ledger where user_id = p_user;
$$;

-- 잔액 확인과 차감 기록을 한 트랜잭션에서 한다. 같은 사용자의 차감은 잠금으로 한 줄로 세운다.
-- 그래서 잔액 1에서 요청 두 개가 동시에 와도 하나만 통과한다. 모자라면 null 을 돌려준다.
create or replace function public.spend_credit(p_user uuid, p_ref text, p_amount integer default 1, p_reason text default 'message')
returns integer
language plpgsql
set search_path = ''
as $$
declare
  balance integer;
begin
  perform pg_advisory_xact_lock(hashtextextended(p_user::text, 0));
  select coalesce(sum(delta), 0) into balance from public.credit_ledger where user_id = p_user;
  if balance < p_amount then
    return null;
  end if;
  insert into public.credit_ledger (user_id, delta, reason, ref) values (p_user, -p_amount, p_reason, p_ref);
  return balance - p_amount;
end;
$$;

-- 브라우저(anon, authenticated)는 publishable key 로 RPC 를 부를 수 있으므로 실행 권한을 거둔다
revoke execute on function public.credit_balance(uuid) from public, anon, authenticated;
revoke execute on function public.spend_credit(uuid, text, integer, text) from public, anon, authenticated;
grant execute on function public.credit_balance(uuid) to service_role;
grant execute on function public.spend_credit(uuid, text, integer, text) to service_role;
