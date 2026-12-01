import {Format} from "../../Format.js";

export class afsImagePackage extends Format
{
	name           = "AFS Image Package";
	ext            = [".img", ".pck"];
	forbidExtMatch = true;
	magic          = [/^geArchive: IMG_AFS(_2)?( |$)/];
	converters     = ["gameextractor[codes:IMG_AFS_2,IMG_AFS]"];
}
