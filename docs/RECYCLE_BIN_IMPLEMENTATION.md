# PowerShell Recycle Bin for `rm` and `del`

## What It Does

The PowerShell session that `execute_powershell` uses sends files deleted with `rm` or `del` to the Recycle Bin on Windows. A file a bot deletes by accident can then be restored.

The code is in `PowerShellSession.__enter__` in `bots/tools/terminal_tools.py`.

## How It Works

When the session starts, it defines a PowerShell function, `Remove-ItemSafely`, and points the aliases `rm` and `del` to it.

- **On Windows**, the function loads the `Microsoft.VisualBasic` assembly. For each path it resolves the full path, then calls `FileSystem.DeleteFile` or `FileSystem.DeleteDirectory` with the `SendToRecycleBin` option.
- **On other systems**, the function calls the standard `Remove-Item` with the same `-Recurse` and `-Force` switches. There is no Recycle Bin, so the deletion is permanent.

## Limits

- Only the aliases `rm` and `del` are changed. A direct call to `Remove-Item` uses the built-in cmdlet and deletes permanently. So do `ri`, `erase`, `rd`, `rmdir`, .NET calls and external programs.
- The function accepts `-Recurse` and `-Force` but ignores them on Windows: a directory always goes to the Recycle Bin with its contents.
- This protects against accidents. It is not a security control. See [Sandboxing.md](Sandboxing.md).

## Usage

```powershell
rm file.txt        # Recycle Bin on Windows
del file.txt       # Recycle Bin on Windows
rm folder          # Recycle Bin on Windows, with its contents
Remove-Item file.txt   # Permanent
```

## Tests

`tests/integration/test_powershell_tool/test_terminal_tools_production_cases.py`, class `TestPowerShellProductionEdgeCases`:

- `test_recycle_bin_functionality`
- `test_recycle_bin_vs_permanent_deletion`

Neither test checks that a file reached the Recycle Bin.

- `test_recycle_bin_functionality` asserts that `Remove-Item`, `rm`, `del` and `Remove-Item -Recurse` each remove their target.
- `test_recycle_bin_vs_permanent_deletion` only prints its findings. It deletes with `Remove-Item`, which is permanent, and it asserts nothing.

A pass shows that deletion works, not that the safeguard works. To check the safeguard, delete a file with `rm` and look in the Recycle Bin.

Both tests are marked `api`, so the default non-API run skips them.

```powershell
pytest tests/integration/test_powershell_tool/test_terminal_tools_production_cases.py -k recycle_bin -v -n0
```

---
*Implemented: 2025-10-24*
