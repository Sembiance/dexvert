import {Format} from "../../Format.js";

export class pec extends Format
{
	name       = "PEC Embroidery File";
	website    = "http://fileformats.archiveteam.org/wiki/PEC";
	ext        = [".pec"];
	safeExt    = ".pec";
	magic      = ["Brother/Babylock/Bernina Home Embroidery format"];	// TrID has a lower case f here, but magic matching is case insensitive so this also matches PES files, the byteCheck keeps those out
	byteCheck  = [{offset : 0, match : [0x23, 0x50, 0x45, 0x43]}];	// #PEC
	converters = ["filestar"];
}
