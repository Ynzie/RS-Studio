# RS_Unpack

Small helper RS Studio uses to read reference charts: it opens Rocksmith 2014
`.psarc` files and writes each guitar/bass arrangement as an XML chart.

    RS_Unpack.exe <output folder> <file.psarc> [more .psarc ...]

It uses the DLC Builder libraries already in the `RSDDC_Build2` folder, so
`RS_Unpack.exe`, `RS_Unpack.dll` and `RS_Unpack.runtimeconfig.json` live there
too (no `RS_Unpack.deps.json` - without it the app finds the libraries next
to it). Needs the .NET 8 runtime, same as RSDDC_Build2.exe.

Build: `dotnet build -c Release -o out` in this folder, then copy those three
files from `out` into `RSDDC_Build2`.
