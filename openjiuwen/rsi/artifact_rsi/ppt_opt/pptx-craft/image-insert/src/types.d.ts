/** Shared declaration-only contracts for the image-insert pipeline. */
export type ImageSource = 'local' | 'wikimedia' | 'network' | 'ai';
export type ImageUsage = 'cover' | 'content';
export type ImageFit = 'cover' | 'contain';

export interface ImageSlot {
  slotId?: string;
  usage?: ImageUsage;
  targetAspectRatio?: string;
  targetWidth?: number;
  targetHeight?: number;
  fit?: ImageFit;
  subjectPosition?: string;
  prompt?: string;
  keywords?: string[];
  wikimediaQueries?: string[];
}

export interface ImageEntry {
  path?: string;
  originalPath?: string;
  sourceUrl?: string;
  sourcePageUrl?: string;
  provider?: string;
  license?: string;
  licenseUrl?: string;
  licenseTier?: 'no-attribution' | 'attribution-required' | 'unknown' | string;
  author?: string;
  attribution?: string;
  retrievedAt?: string;
  type?: ImageSource | string;
  description?: string;
  entities?: unknown[];
  filename?: string;
  width?: number | null;
  height?: number | null;
  size?: number | null;
  mimeType?: string | null;
  score?: number;
  matchedKeywords?: string[];
  usage?: ImageUsage;
  slotId?: string;
  targetAspectRatio?: string;
  targetWidth?: number;
  targetHeight?: number;
  fit?: ImageFit;
  subjectPosition?: string;
}

export interface PageInfoEntry {
  pageNum?: number;
  title?: string;
  description?: string;
  type?: string;
  needCount?: number;
  keywords?: string[];
  visualStrategy?: string;
  imageMode?: string;
  userPrompt?: string;
  content?: string;
  imageStyle?: string;
  colorTone?: string;
  avoid?: string[];
  requirementSource?: string;
  wikimediaQueries?: string[];
  imageSlots?: ImageSlot[];
}

export type PageInfoMap = Record<string, PageInfoEntry>;
export type PageImageMap = Record<string, ImageEntry[]>;

export interface ValidationFinding {
  page: number;
  file: string;
  rule: string;
  reason: string;
}

export interface ValidationFallback {
  page: number;
  file: string;
  score: number;
  source?: string;
}

export interface ValidationUnderfilled {
  page: number;
  need: number;
  got: number;
}

export interface DegradedRequirement {
  page: number;
  mode: string;
  requested: string;
  reason: string;
  expected: number;
  got: number;
  fallback: string;
}

export interface ValidationReport {
  dropped: ValidationFinding[];
  fallbackFilled: ValidationFallback[];
  underfilled: ValidationUnderfilled[];
  warnings: ValidationFinding[];
  degradedRequirements: DegradedRequirement[];
}

export interface ResolutionFloor {
  minWidth: number;
  minHeight: number;
}

export interface ResolutionValidationOptions {
  resolutionFloors: Record<ImageUsage, ResolutionFloor>;
}

export interface FallbackValidationOptions extends ResolutionValidationOptions {
  fallbackFloor: number;
}

export interface WarningValidationOptions {
  softWarnings: {
    fileSize: Record<ImageUsage, number>;
    aspectRatioTolerance: number;
  };
}

export interface ValidationOptions extends FallbackValidationOptions, WarningValidationOptions {
  crossPageDedup?: boolean;
}

export interface ValidateAndFillInput {
  pageImageMap: PageImageMap;
  pageInfo?: PageInfoMap;
  localPool?: ImageEntry[];
  networkPool?: ImageEntry[];
  options?: ValidationOptions;
}

export interface ValidationResult {
  pageImageMap: PageImageMap;
  report: ValidationReport;
}

export interface ImageMapMetadata {
  total_pages: number;
  pages_with_images: number;
  local_images_used: number;
  network_images_used: number;
  wikimedia_images_used?: number;
  ai_images_used: number;
  source_status?: Record<string, unknown>;
  validation?: ValidationReport;
  degraded_requirements?: DegradedRequirement[];
}
