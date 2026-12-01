import {xu} from "xu";
import {Format} from "../../Format.js";

export class criAHX extends Format
{
	name           = "CRI AHX";
	ext            = [".ahx"];
	forbidExtMatch = true;
	magic          = ["CRI AHX (ahx)", "vgmstream: ahx"];
	converters     = ["ffmpeg[format:ahx][outType:mp3]", "vgmstream[types:ahx]"];
}
