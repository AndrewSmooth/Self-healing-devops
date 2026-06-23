package com.example;

import org.junit.jupiter.api.Test;
import static org.junit.jupiter.api.Assertions.assertEquals;

class CalculatorTest {
    @Test
    void squareReturnsXSquared() {
        Calculator c = new Calculator();
        // Wrong expectation: 3 * 3 = 9, not 100. The bug is in the test, not the prod code.
        assertEquals(100, c.square(3));
    }
}
