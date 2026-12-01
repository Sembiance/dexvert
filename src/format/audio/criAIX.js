import {Format} from "../../Format.js";
import {_FFMPEG_CONVERTERS_BUILDER} from "../../program/video/ffmpeg.js";

export class criAIX extends Format
{
	name           = "CRI AIX Audio";
	ext            = [".aix"];
	forbidExtMatch = true;
	magic          = ["CRI AIX (aix)", "vgmstream: aix", /^fmt\/841( |$)/];
	metaProvider   = ["ffprobe[libre]"];
	converters     = dexState => [_FFMPEG_CONVERTERS_BUILDER({dexState, format : "aix", outType : "mp3", libre : true}), "vgmstream[types:aix]"];
}
