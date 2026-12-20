// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

import LegalLayout from '../components/layout/LegalLayout';
import { termsContent } from '../content/legal';

export default function Terms() {
  return (
    <LegalLayout
      title={termsContent.title}
      lastUpdated={termsContent.lastUpdated}
      sections={termsContent.sections}
    />
  );
}
