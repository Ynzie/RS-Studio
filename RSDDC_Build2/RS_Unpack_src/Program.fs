// RS_Unpack: reads Rocksmith 2014 .psarc files and writes each instrumental
// arrangement as an XML chart (the same format DLC Builder and EOF use).
// Usage: RS_Unpack <output folder> <file.psarc> [more .psarc ...]
// Prints one line per arrangement written: "XML <path>", or "FAIL <psarc> <reason>".
open System
open System.IO
open Rocksmith2014.PSARC
open Rocksmith2014.SNG
open Rocksmith2014.Common
open Rocksmith2014.Conversion

[<EntryPoint>]
let main argv =
    if argv.Length < 2 then
        eprintfn "usage: RS_Unpack <output folder> <file.psarc> ..."
        2
    else
        let outDir = argv.[0]
        Directory.CreateDirectory outDir |> ignore
        let mutable failed = 0
        for p in argv |> Array.skip 1 do
            let tag = Path.GetFileNameWithoutExtension p
            let platform = if tag.EndsWith "_m" then Platform.Mac else Platform.PC
            try
                use ps = PSARC.OpenFile p
                for n in ps.Manifest do
                    if n.EndsWith ".sng" && not (n.Contains "vocals") then
                        let tmp = Path.Combine(outDir, Guid.NewGuid().ToString("N") + ".sng")
                        try
                            ps.InflateFile(n, tmp) |> Async.AwaitTask |> Async.RunSynchronously
                            let sng = SNG.readPackedFile tmp platform |> Async.RunSynchronously
                            let x = Path.Combine(outDir, tag + "__" + Path.GetFileNameWithoutExtension n + ".xml")
                            (ConvertInstrumental.sngToXml None sng).Save x
                            printfn "XML %s" x
                        finally
                            if File.Exists tmp then File.Delete tmp
            with e ->
                failed <- failed + 1
                printfn "FAIL %s %s" p (e.Message.Replace('\n', ' '))
        if failed > 0 then 1 else 0
