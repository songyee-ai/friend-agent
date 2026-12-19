-- 결제 주문. 0002_credits.sql 다음에 SQL Editor에 붙여 넣어 실행한다.
--
-- 결제를 시작하기 전에 주문을 대기(pending) 상태로 먼저 저장한다. 승인할 때 이 금액과 비교한다.
-- 사용자 데이터 전체 삭제(DELETE /api/data)를 해도 주문은 지우지 않는다. 돈이 오간 기록이기 때문이다.
-- 0001, 0002와 같이 RLS를 켜고 정책은 만들지 않는다. 서버(secret key)만 읽고 쓴다.

create table if not exists public.orders (
  id text primary key check (id ~ '^[A-Za-z0-9_=-]{6,64}$'),  -- 토스페이먼츠 orderId 규칙
  user_id uuid not null references auth.users (id) on delete cascade,
  product_id text not null,
  amount integer not null check (amount > 0),      -- 서버가 상품표에서 찾은 금액
  credits integer not null check (credits > 0),    -- 승인되면 쌓을 크레딧
  status text not null default 'pending' check (status in ('pending', 'done', 'failed')),
  payment_key text,
  approved_at timestamptz,                         -- 토스페이먼츠 승인 응답의 approvedAt
  fail_code text,
  created_at timestamptz not null default now()
);
create index if not exists orders_user_idx on public.orders (user_id, created_at);

alter table public.orders enable row level security;

-- 주문 완료와 크레딧 지급을 한 트랜잭션으로 묶는다.
-- 대기 상태인 주문만 완료로 바꾸므로, 같은 주문으로 두 번 불러도 크레딧은 한 번만 쌓인다(두 번째는 null).
-- 원장 ref 도 order:주문번호 로 유일해서 한 겹 더 막는다.
create or replace function public.complete_order(p_order text, p_payment_key text, p_approved_at timestamptz)
returns integer
language plpgsql
set search_path = ''
as $$
declare
  o record;
begin
  update public.orders
     set status = 'done', payment_key = p_payment_key, approved_at = p_approved_at
   where id = p_order and status = 'pending'
  returning user_id, credits into o;
  if not found then
    return null;
  end if;
  insert into public.credit_ledger (user_id, delta, reason, ref)
  values (o.user_id, o.credits, 'purchase', 'order:' || p_order)
  on conflict (ref) do nothing;
  return o.credits;
end;
$$;

revoke execute on function public.complete_order(text, text, timestamptz) from public, anon, authenticated;
grant execute on function public.complete_order(text, text, timestamptz) to service_role;
