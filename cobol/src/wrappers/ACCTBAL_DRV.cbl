       IDENTIFICATION DIVISION.
       PROGRAM-ID. ACCTBAL-DRV.
      *> Thin CLI wrapper invoking ACCTBAL via fixed-width binary files.

       ENVIRONMENT DIVISION.
       INPUT-OUTPUT SECTION.
       FILE-CONTROL.
           SELECT REQ-FILE ASSIGN TO WS-REQ-PATH
               ORGANIZATION IS SEQUENTIAL
               ACCESS MODE IS SEQUENTIAL
               FILE STATUS IS WS-STATUS.
           SELECT RESP-FILE ASSIGN TO WS-RESP-PATH
               ORGANIZATION IS SEQUENTIAL
               ACCESS MODE IS SEQUENTIAL
               FILE STATUS IS WS-STATUS.

       DATA DIVISION.
       FILE SECTION.
       FD  REQ-FILE
           RECORD CONTAINS 54 CHARACTERS.
       01  FD-REQ-REC              PIC X(54).

       FD  RESP-FILE
           RECORD CONTAINS 54 CHARACTERS.
       01  FD-RESP-REC             PIC X(54).

       WORKING-STORAGE SECTION.
       01  WS-REQ-PATH             PIC X(256) VALUE SPACES.
       01  WS-RESP-PATH            PIC X(256) VALUE SPACES.
       01  WS-STATUS               PIC X(2) VALUE SPACES.
       01  WS-BUFFER               PIC X(54) VALUE SPACES.

       PROCEDURE DIVISION.
       MAIN-PARA.
           ACCEPT WS-REQ-PATH FROM ENVIRONMENT "MAINFRAME_REQ_FILE"
           ACCEPT WS-RESP-PATH FROM ENVIRONMENT "MAINFRAME_RESP_FILE"

           IF WS-REQ-PATH = SPACES OR WS-RESP-PATH = SPACES
               DISPLAY "Missing MAINFRAME_REQ_FILE/MAINFRAME_RESP_FILE"
               MOVE 16 TO RETURN-CODE
               STOP RUN
           END-IF

           OPEN INPUT REQ-FILE
           IF WS-STATUS NOT = "00"
               DISPLAY "Failed to open request file: " WS-STATUS
               MOVE 16 TO RETURN-CODE
               STOP RUN
           END-IF
           READ REQ-FILE INTO WS-BUFFER
           CLOSE REQ-FILE

           CALL "ACCTBAL" USING WS-BUFFER

           OPEN OUTPUT RESP-FILE
           IF WS-STATUS NOT = "00"
               DISPLAY "Failed to open response file: " WS-STATUS
               MOVE 16 TO RETURN-CODE
               STOP RUN
           END-IF
           WRITE FD-RESP-REC FROM WS-BUFFER
           CLOSE RESP-FILE

           MOVE 0 TO RETURN-CODE
           STOP RUN.
