import {Format} from "../../Format.js";

export class vp3 extends Format
{
	name       = "VP3 Embroidery File";
	website    = "http://fileformats.archiveteam.org/wiki/VP3";
	ext        = [".vp3"];
	safeExt    = ".vp3";
	magic      = ["VP3 sewing machine file", /^fmt\/2002( |$)/];
	byteCheck  = [{offset : 0, match : [0x25, 0x76, 0x73, 0x6D, 0x25]}];	// %vsm%
	converters = ["filestar"];
}
