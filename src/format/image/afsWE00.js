import {Format} from "../../Format.js";

export class afsWE00 extends Format
{
	name       = "AFS WE00 Image";
	magic      = [/^geViewer: AFS_AFS_WE00( |$)/];
	converters = ["gameextractor[renameOut][codes:AFS_AFS_WE00]"];
}
