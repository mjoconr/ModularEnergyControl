# Hardware Module Refactor Plan

## Summary
- Make hardware integrations first-class modules with explicit capabilities, telemetry provenance, and transport boundaries.
- Keep the current OpenAPI-based AlphaESS path working while adding an AlphaESS Smile5 Modbus telemetry module over TCP or serial.
- Preserve the API/UI compatibility bridge during the transition.

## Implementation
- Add normalized capability and telemetry provenance fields to battery and inverter contracts.
- Migrate policy config from `alpha_compatible_tuning` toward generic `tuning` keys, while keeping legacy keys as compatibility input.
- Select the policy battery from module metadata instead of assuming `snapshot.batteries[0]`.
- Add shared Modbus transport support for TCP and serial.
- Add `alphaess_smile5_modbus` as a battery module type with configurable register map and telemetry-only behavior in v1.
- Keep GoodWe and AlphaESS OpenAPI adapters working, but emit the new capability/provenance metadata.

## Verification
- Preserve existing policy parity for the current Amber + AlphaESS OpenAPI + GoodWe setup.
- Add tests for the Smile5 Modbus battery module.
- Add tests for generic tuning keys and primary-battery selection.
