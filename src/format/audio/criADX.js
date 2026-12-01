import {xu} from "xu";
import {Format} from "../../Format.js";

export class criADX extends Format
{
	name           = "CRI ADX";
	ext            = [".adx"];
	forbidExtMatch = true;
	magic          = ["ADX lossy compressed audio", "CRI ADX ADPCM audio", "CRI ADX (adx)", "vgmstream: adx", /^fmt\/840( |$)/];
	converters     = ["ffmpeg[format:adx][outType:mp3]", "vgmstream[types:adx]"];
}
