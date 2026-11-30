import {xu} from "xu";
import {Program} from "../../Program.js";

export class filestar extends Program
{
	website = "https://filestar.com/";
	package = "media-gfx/filestar";	// installed with: npm install -g filestar
	flags   = {
		outType : "Which format to output: png or svg. Default: png"
	};
	notes = xu.trim`
		Closed source CLI, free for 50 runs per machine, then it exits with code 5 unless FILESTAR_LICENSE_KEY is set.
		Each run needs network: it checks the licence and downloads the plugin for the format on first use (Embroidery is about 50 MB).
		Filestar keeps its licence state and plugins under XDG_CONFIG_HOME and XDG_DATA_HOME, so those point at a fixed dir instead of the per run HOME, otherwise every run downloads the plugin again.
		--cloud Disallowed keeps the conversion on this machine. The output is byte identical between runs of the same plugin version.`;

	bin        = "filestar";
	args       = r => ["-i", r.inFile(), "-c", `convert to ${r.flags.outType || "png"}`, "--output-dir", r.outDir(), "--overwrite", "--cloud", "Disallowed", "--timeout", "120s"];
	outExt     = r => `.${r.flags.outType || "png"}`;
	runOptions = r => ({timeout : xu.MINUTE*3, env : {HOME : r.f.homeDir.absolute, XDG_CONFIG_HOME : "/var/lib/filestar/config", XDG_DATA_HOME : "/var/lib/filestar/data"}});
	renameOut  = true;
}
