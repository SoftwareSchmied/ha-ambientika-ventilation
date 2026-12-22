# Troubleshooting, diagnostics and privacy

Back to the [README](../README.md).

## Troubleshooting

- **Invalid credentials:** Sign in to the mobile app with the same credentials,
  then use **Reconfigure** in Home Assistant.
- **No devices found:** Confirm the account already contains a fully configured
  Ambientika device.
- **Values update slowly:** The unit first reports to the vendor cloud; Home
  Assistant then polls that status. A short delay is expected.
- **Rate limiting:** Leave the default interval unchanged. Diagnostics count
  rate-limit events without exposing request content.
- **No local data (data source `cloud`):** The units' broadcasts must reach Home
  Assistant. Check the network (VLAN, Docker host networking) as described in
  [Local data](LOCAL_DATA.md); the integration works with the cloud alone.
- **A single device is unavailable:** Confirm it is online in the Ambientika
  app. Other devices continue updating during an isolated failure.
- **Controls are unavailable:** Disable the weekly schedule first. If the
  filter status is `Bad` (shown as "Needs cleaning"), clean the filter and use
  **Reset filter status**.

For a support request, attach downloaded diagnostics. Keep raw cloud responses,
tokens, packet captures, and account details private.

## Diagnostics and privacy

Download diagnostics from **Settings → Devices & services → Ambientika
→ ⋮ → Download diagnostics**. Diagnostics include integration and
entry versions, detected capabilities, request/status counters, update
duration and its recent history, failure causes, token expiry date, request
metrics including the structure (keys and types, never values) of the last
response per endpoint, a firmware history, and active conditions; per-device
diagnostics are available too. Passwords, JWTs, email addresses, room/house
names, full serial numbers, exact API payloads, and callback URLs are excluded.
