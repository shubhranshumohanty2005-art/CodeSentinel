// Copyright (c) 2026 Shubhranshu Mohanty. All rights reserved.
// Proprietary and confidential. See LICENSE and TERMS.md.

import LegalLayout from '../components/layout/LegalLayout';
import { refundContent } from '../content/legal';

export default function Refund() {
  return (
    <LegalLayout
      title={refundContent.title}
      lastUpdated={refundContent.lastUpdated}
      sections={refundContent.sections}
    />
  );
}
