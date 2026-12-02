import {Format} from "../../Format.js";

export class jef extends Format
{
	name       = "Janome Embroidery File";
	website    = "http://fileformats.archiveteam.org/wiki/JEF";
	ext        = [".jef"];
	safeExt    = ".jef";
	magic      = ["Janome NH10000 Sewing Machine Stitch"];
	byteCheck  = [{offset : 2, match : [0x00, 0x00]}, {offset : 5, match : [0x00, 0x00, 0x00]}];	// header starts with a 32-bit stitch offset (always small) and a 32-bit flag (0x0A or 0x14)
	converters = ["filestar"];
}
