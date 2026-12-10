-- v1 parity for the /shares management view: the "Consumed" section shows the IP and
-- User-Agent that redeemed each one-time link. v1 stored these on the share_tokens row;
-- ocellio only had them in the events audit log. Additive: populated on consume going
-- forward (historical rows stay NULL).
ALTER TABLE share_tokens
  ADD COLUMN consumed_ip text,
  ADD COLUMN consumed_ua text;
